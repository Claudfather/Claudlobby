"""A team on a computer the newer setup started with no team: its plan, its start and its finish. It is the computer's first
team or, for choices of form 3 (``team_choices.starts_beside``), one more beside the teams there.

The run that adds the team (the computer run's team intent, ``host_owner_setup._team_run``) asks one
card between the two entry points:

- ``plan_team`` composes the team ``first_team_source()`` names for the person's goal, keeps the exact
  team-file bytes and every input they were made from in one plan row, and composes the card from
  those bytes. It writes nothing under ``local/`` and takes no update record: a plan never started
  leaves only its row, which the next plan replaces.
- ``start_team`` runs the updater's addition for that plan (``git_update.start_addition``): the
  addition's record first, then this start's row keyed on its request id, then the team file, the
  render checked against the plan, the project folder, and dispatch. It never waits for the updater.
  A start that stops before it is handed to the updater is cleared by the next one; its row then
  reads ``cleared``. A team file the person changed meanwhile is kept beside its place, and the next
  card names it (``kept_file``).

``plan_choices`` is ``plan_team`` for a team a person put together (``team_choices.py``): the same admission, row and
start, with the team, its file and its card from ``team_from_choices.make``. Its mission is in the team file, and
it has no goal, so nothing is sent on the person's behalf and its lead greets them. Beside other teams it is looked at
first as ``claudlobby fleet add`` does (``_ready_beside``), and its card names every bot that restarts for it.

The finish (``host_owner_setup._card_messages``, through ``StartCard``) applies only what the card
showed: messages on for this team under the card's name, with them answers to its bots' questions when
the card said so (``answers``), and the goal sent once to its lead. A start with no goal (the
workspace's Start team) sends nothing on the person's behalf: its team file has no mission, and its
lead's first prompt has it greet the person and ask what to work on (``commands/setup.py``
``TEAM_KICKOFF``), once the finish has let them message each other.
``team_state`` is the parts read's ``team.start``; ``team_added`` is ``start_state``'s marker. Both
tables live in the owner's access database, created by the first write.
"""
import json
import os
from pathlib import Path
import time
import unicodedata
from uuid import uuid4

from ..git_update import _digest
from .owner_access import AccessDenied, AccessUnavailable
from .provider_signin import _names

_PLANS = ("CREATE TABLE IF NOT EXISTS team_plans(plan_id TEXT PRIMARY KEY,created_at REAL NOT NULL,"
          "expires_at REAL NOT NULL,payload TEXT NOT NULL)")
_STARTS = ("CREATE TABLE IF NOT EXISTS team_starts(request_id TEXT PRIMARY KEY,plan_id TEXT NOT NULL,"
           "created_at REAL NOT NULL,state TEXT NOT NULL CHECK(state IN('prepared','dispatched','cleared')),"
           "payload TEXT NOT NULL)")


#: The most a plan or start waits for one git command: both run while another entry may be waiting.
GIT_SECONDS = 20
#: How many names the plan tries (``first-project``, ``first-project-2``, ...) before it gives up.
MAX_NAMES = 20


class ProjectTaken(Exception):
    """The plan's project repository was taken between the plan and the start."""


class ProjectUnavailable(Exception):
    """The computer could not make the plan's project repository (git or the folder failed)."""


def _starts(conn):
    """Every team start, newest first; none before the first."""
    if "team_starts" not in _names(conn):
        return []
    return [{**dict(row), "payload": json.loads(row["payload"])}
            for row in conn.execute("SELECT * FROM team_starts ORDER BY created_at DESC")]


def _planning(root):
    """One plan at a time (``busy`` otherwise); the parts read shows ``planning`` while one is held."""
    from .owner_setup import private_lease, state_lease_path
    return private_lease(state_lease_path(root, "team-plan.lock"), busy=lambda: AccessDenied("busy"))


def _planning_now(root):
    """Whether a plan is being made. No lease file: none ever was, since it is never removed. One that is
    there and cannot be read raises AccessUnavailable: nobody can say."""
    from .owner_setup import lease_held, state_lease_path
    path = state_lease_path(root, "team-plan.lock")
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        pass  # there or not, nobody can say: neither can the lease's own reader
    held = lease_held(path)
    if held is None:
        raise AccessUnavailable("the team plan's lease cannot be read")
    return held


def _kept_file(start):
    """Where clearing ``start`` kept a team file the person had changed; None when it kept none."""
    from ..git_update import set_aside_path
    aside = set_aside_path(Path(start["payload"]["path"]), start["request_id"])
    return aside if os.path.lexists(aside) else None


def _clear(access, installation):
    """Clearing, first thing: a team start that was never handed to the updater, behind the operator
    gate. Returns the update record that stands; ``busy`` while another update holds the lock.

    Every start row left ``prepared`` is marked cleared here, under the same lock, except the standing
    record's own and one whose team the committed configuration lists: that start was handed to the
    updater and its mark was lost, and ``_handed`` reads it as handed, even once a later update's
    record stands. Any other was never handed over. A start whose changed team file was kept is over
    too, whatever its mark (``team_state`` answers ``failed`` for it until then)."""
    from ..git_update import UpdateBusyError, UpdateError, UpdateStore, clear_unfinalized_addition
    try:
        with UpdateStore(installation) as store:
            starts = []
            if os.path.lexists(access.path):
                with access._connection() as conn:
                    starts = [start for start in _starts(conn) if start["state"] != "cleared"]
            record = clear_unfinalized_addition(store, own_starts={start["request_id"] for start in starts})
            standing = None if record is None else record.get("request_id")
            fleets = _committed(access.root, installation)
            over = [start["request_id"] for start in starts if start["request_id"] != standing and (
                _kept_file(start) is not None or start["state"] == "prepared" and start["payload"]["fleet"] not in fleets)]
            if over:
                with access._connection(write=True) as conn:
                    conn.execute("UPDATE team_starts SET state='cleared' WHERE request_id IN "
                                 "(" + ",".join("?" * len(over)) + ")", over)
            return record
    except UpdateBusyError:
        raise AccessDenied("busy") from None
    except UpdateError:
        if not _committed(access.root, installation):
            raise
        # As ``fleet add`` says it. Mostly an update that was cut off: it is closed now, and left bots of a team here down.
        raise AccessDenied("busy") from None


def _admitted(access, package, record, *, beside=False):
    """The facts both entry points require, refused in the team run's order: started (``not_started``),
    Claude linked (``not_linked``), no team (``team_exists``) unless this one starts ``beside`` others, no update in the
    way (``busy``), and no team approval of today's guide. Returns the owner's revision and the workspace binding's snapshot."""
    from .owner_source import STARTED, start_state
    from .provider_signin import SigninRefused, environment_linked, team_retained
    state = start_state(access.root, package.installation)
    if state not in STARTED:
        raise AccessDenied("not_started")
    try:
        linked = environment_linked(access.root)
    except (SigninRefused, OSError):
        linked = False
    if not linked:
        raise AccessDenied("not_linked")
    if state == "team_added" and not beside:
        raise AccessDenied("team_exists")
    if record is not None and (record["phase"] != "done" or record.get("health_errors")):
        raise AccessDenied("busy")
    with access._connection(write=True) as conn:
        if team_retained(access, conn):
            raise AccessDenied("use_full_guide")
        return access.connected().standing(conn)


def _project(name):
    """The plan's project repository, ``~/claudfather-projects/<name>.git``: absent, or exactly a fresh
    starter project (what an earlier start that stopped left). A name taken by anything else, or a
    projects folder that is not a plain folder, refuses ``project_exists``. A git that cannot run or
    times out is not a taken name: it refuses ``project_unavailable``."""
    from ..command_result import CommandFailure
    from ..commands.setup import _local_project
    from ..git_projects import PROJECTS_FOLDER, ProjectGitError, is_fresh_project, git_timeout
    path = Path.home().resolve() / PROJECTS_FOLDER / f"{name}.git"
    try:
        _local_project(str(path), present=False)
    except CommandFailure:
        raise AccessDenied("project_exists") from None
    try:
        with git_timeout(GIT_SECONDS):
            if os.path.lexists(path) and not is_fresh_project(path, name):
                raise AccessDenied("project_exists")
    except ProjectGitError:
        raise AccessDenied("project_unavailable") from None
    return path


def _free_project():
    """The first free project name: ``first-project``, then ``first-project-2`` and so on, and its path.
    ``project_exists`` when none of the first ``MAX_NAMES`` is free, or the projects folder is no plain
    folder. Only a taken name moves on: git trouble (``project_unavailable``) stops at the first name.
    Read-only: nothing is created."""
    from .starter_team import DEFAULT_PROJECT
    for number in range(1, MAX_NAMES + 1):
        name = DEFAULT_PROJECT if number == 1 else f"{DEFAULT_PROJECT}-{number}"
        try:
            return name, _project(name)
        except AccessDenied as exc:
            if exc.code != "project_exists":
                raise
    raise AccessDenied("project_exists")


def free_project_name():
    """The name the next team start would use, for the owner's reads: ``_free_project``'s, read-only.
    When no name can be settled (none free, or git trouble) the first name, which the start then
    refuses or replaces as it does today."""
    from .starter_team import DEFAULT_PROJECT
    try:
        return _free_project()[0]
    except AccessDenied:
        return DEFAULT_PROJECT


def _make_project(path, name):
    """The plan's project repository, once the render matched the plan: made now, or reused while it still
    holds exactly its starting commit. A name taken since the plan is ``ProjectTaken``; git or the folder
    failing is ``ProjectUnavailable``. Clearing never removes it."""
    from ..git_projects import ProjectGitError, ensure_local_project, git_timeout
    try:
        with git_timeout(GIT_SECONDS):
            ensure_local_project(path, name)
    except ProjectGitError as exc:
        if exc.reason == "project_exists":
            raise ProjectTaken() from None
        raise ProjectUnavailable() from None
    except OSError:
        raise ProjectUnavailable() from None


def _shown_path(name):
    """The project as the card and the start's row write it: the home folder as ``~``."""
    from ..git_projects import PROJECTS_FOLDER
    return f"~/{PROJECTS_FOLDER}/{name}.git"


def _inputs(access, package, goal, name, project):
    """The team file's exact bytes, and everything a plan binds: those bytes' digest and every input
    they were made from (the goal, the folders, the revision, the committed configuration, the settings)."""
    from .starter_team import compose, first_team_source
    content = compose(goal, package, name)
    return content, {"goal": goal, "project": {"name": name, "path": str(project)},
                     **_bound(access, package, first_team_source()["fleet"], content)}


def _bound(access, package, fleet, content):
    """What every plan binds of ``fleet``'s file and of the computer it goes to."""
    from ..active_config import read_current_config
    from ..config import host_override_path
    try:
        settings = _digest(host_override_path().read_bytes())
    except FileNotFoundError:
        settings = None
    return {"path": str(access.root / "local" / fleet / "fleet.yaml"),
            "sha256": _digest(content), "revision": package.source_revision,
            "config": read_current_config(access.root, installation=package.installation)["fingerprint"],
            "settings": settings}


def _taken_teams(access, package):
    """Every name a new team can't have: a team here, a folder under ``local/``, and a team in the records, whose
    tasks and messages would mix with the new one's."""
    from contextlib import closing
    import sqlite3
    from .db import connect_ro, db_file
    from .identity import aliases_of_kind
    from .schema_state import require_current_schema
    local = access.root / "local"
    with access._connection() as conn:
        cleared = [start for start in _starts(conn) if start["state"] == "cleared"]
    folders, kept = {Path(start["payload"]["path"]).parent for start in cleared}, {_kept_file(start) for start in cleared}

    def left(folder):  # a cleared start's own, with nothing in it but changed team files kept there: a free name again
        return folder in folders and not folder.is_symlink() and folder.is_dir() and set(folder.iterdir()) <= kept
    here = {item.name for item in local.iterdir() if not left(item)} if local.is_dir() else set()
    taken = _committed(access.root, package.installation) | here
    try:
        with closing(connect_ro(db_file(access.root))) as conn:
            conn.execute("BEGIN")
            require_current_schema(conn)
            return taken | set(aliases_of_kind(conn, "fleet"))
    except (sqlite3.Error, RuntimeError) as exc:  # held by another write, or of another version
        raise AccessUnavailable("the records cannot be read") from exc


def _in_teams(access, package):
    """The projects on this computer that its teams have, as paths."""
    from ..active_config import read_current_config, snapshot_context
    current = read_current_config(access.root, installation=package.installation)
    teams = [snapshot_context(access.root, fleet, item, bot=None, package=package).fleet
             for fleet, item in current["fleets"].items()]
    return {Path(project.local) for team in teams for bot in team.bots.values() for project in bot.projects if project.local}


def _taken_projects(access, package):
    """Every project's name in the projects folder, but one that a start here which stopped left behind, still fresh, and
    that no team here has by now. Only such a one is looked into: no other repository of the person's can slow a start or
    stop it."""
    from ..git_projects import PROJECTS_FOLDER, ProjectGitError, is_fresh_project, git_timeout
    folder = Path.home().resolve() / PROJECTS_FOLDER
    with access._connection() as conn:
        left = {start["payload"]["project"]["name"] for start in _starts(conn)
                if start["state"] == "cleared" and start["payload"].get("project")}
    taken = {path.stem for path in folder.glob("*.git")} if folder.is_dir() else set()
    left &= taken
    used = _in_teams(access, package) if left else set()
    for name in left:
        if folder / f"{name}.git" in used:
            continue
        try:
            with git_timeout(GIT_SECONDS):
                if is_fresh_project(folder / f"{name}.git", name):
                    taken.remove(name)
        except ProjectGitError:
            raise AccessDenied("project_unavailable") from None
    return taken


def _choice_inputs(access, package, asked):
    """``_inputs`` for a team a person put together (``asked``: ``{"choices", "team_id"}``). It also binds the card
    as shown, the website's id for the team and the Claude account folder. Raises ``ChoicesRefused``."""
    from ..team_from_choices import make
    from ..git_projects import PROJECTS_FOLDER
    from .starter_team import folders
    account = folders()[1]
    made = make(asked["choices"], package, account_directory=account,
                projects_directory=Path.home().resolve() / PROJECTS_FOLDER,
                taken_teams=_taken_teams(access, package), taken_projects=_taken_projects(access, package))
    name = made.names.project
    project = None if name is None else {"name": name, "path": str(_project(name))}
    # ``answers`` is there only when the page asked for it. Who restarts isn't bound here: ``_restarts``.
    return made.content, {"goal": None, **asked, "mission": made.choices.mission, "fleet": made.names.team,
                          "card": {**made.card, "restart": [], **({"answers": True} if made.choices.answers else {})},
                          "account": str(account), "project": project,
                          **_bound(access, package, made.names.team, made.content)}


def _ready_beside(access, package, inputs, content, *, live=True):
    """With other teams here: refuses what would stop this one's start, in ``team_add``'s words, while they all still run;
    ``unreadable`` when it can't be told."""
    from ..active_config import read_current_config
    from ..team_add import TeamAddRefused, ready_beside
    try:
        current = read_current_config(access.root, installation=package.installation, revision=package.source_revision)
        if current["fleets"]:
            ready_beside(package, current, Path(inputs["path"]), content, live=live)
    except TeamAddRefused as exc:  # ``team_file``: a team's file, here or the new one, that can't be read
        raise AccessDenied("unreadable" if exc.code == "team_file" else exc.code) from None
    except (OSError, ValueError, RuntimeError):
        raise AccessDenied("unreadable") from None


def _restarts(access, package, inputs):
    """What the card says of the other teams: ``restart``, every bot that restarts for this start, with its team and its
    step (``too_many_restarts`` when a card can't name them all), and ``names`` where a person gave some. A team that
    goes by the new one's name is left to its short one."""
    from ..team_choices import spoken
    from .mission_read import with_names
    from .team_projects import restarting
    try:
        rows = restarting(access, package, inputs["fleet"])
    except AccessDenied as exc:
        raise AccessDenied("too_many_restarts" if exc.code == "too_many_bots" else exc.code) from None
    names = with_names({"fleet": inputs["fleet"]}, access.root, package.installation,
                       [(row["fleet"], row["bot"]) for row in rows]).get("names", {"teams": {}, "bots": {}})
    new = spoken(inputs["card"]["team"]["shown"])
    names = {**names, "teams": {team: name for team, name in names["teams"].items() if spoken(name) != new}}
    return {"restart": rows, **({"names": names} if any(names.values()) else {})}


def _fingerprint(inputs):
    return _digest(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode("utf-8"))


#: Unicode categories a team run's goal never carries: line and paragraph separators, format characters,
#: private use, unassigned and surrogate code points.
_UNCARRIED = frozenset(("Zl", "Zp", "Cf", "Co", "Cn", "Cs"))


def _one_paragraph(goal):
    """The team file's goal rule, made stricter for a goal from the team run: no C1 control (YAML reads
    U+0085 as a line break) and no character of ``_UNCARRIED``, except U+200D, the zero-width joiner,
    so emoji sequences stay whole. The command line's ``--goal`` keeps the team file's rule."""
    from ..commands.setup import one_paragraph_goal
    return one_paragraph_goal(goal) and not any(
        0x80 <= ord(char) <= 0x9F or char != "\u200d" and unicodedata.category(char) in _UNCARRIED for char in goal)


def plan_team(access, goal=None, *, checked=None):
    """The plan for ``goal``, or for a team with no goal (None): the operator gate (``operator_checked``), then clearing,
    then the refusals, then the plan row and the card. The team is ``first_team_source()``'s, over a
    new git project the plan names: the first free of ``first-project``, ``first-project-2`` and so on
    (``project_exists`` when none is). After ``_admitted``'s refusals, a goal the team file cannot
    carry as one paragraph refuses ``goal_format``.

    The card is composed from the kept bytes in memory: the goal exactly as the team file carries it
    (null for a start with none, whose team file has no mission), the bots, what they
    can do and ask first, and the project's repository. ``kept_file`` is on it only when the last start's
    team file, which the person had changed, was kept: where it is now. Writes only the plan row. The
    answer carries the project's name too, which the start is given back.
    """
    from ..commands.operator_check import operator_checked
    from .owner_setup import PLAN_SECONDS, managed_setup
    from .starter_team import composed_team, first_team_source, written_goal
    root = access.root
    operator_checked(root, checked)
    source = first_team_source()
    package = managed_setup(root)
    with _planning(root):
        owner_revision, binding = _admitted(access, package, _clear(access, package.installation))
        if goal is not None and not _one_paragraph(goal):
            raise AccessDenied("goal_format")
        name, folder = _free_project()
        content, inputs = _inputs(access, package, goal, name, folder)
        team = composed_team(root, package, content)
        card = {"goal": written_goal(content), "fleet": source["fleet"], "project": _shown_path(name),
                "team": {key: team[key] for key in ("owner", "can", "asks_first", "members")}}
        if card["goal"] != goal:
            raise AccessDenied("setup_denied")
        return {**_keep_plan(access, content, inputs, card, owner_revision, binding, PLAN_SECONDS), "project": name}


def _keep_plan(access, content, inputs, card, owner_revision, binding, seconds):
    """The one kept plan, in place of any other, for ``seconds``, with its card. ``kept_file`` is on the card when the
    last start left a team file the person had changed; it is no part of what the yes binds. The bots that the card
    says restart are kept beside what it binds: the start looks for one that isn't among them (``all_named``)."""
    from .starter_team import _plain_home
    plan_id, fingerprint = str(uuid4()), _fingerprint(inputs)
    with access._connection(write=True) as conn:
        now = access._now()
        if (last := _starts(conn)[:1]) and (kept := _kept_file(last[0])) is not None:
            card = {**card, "kept_file": _plain_home(str(kept))}
        conn.execute(_PLANS)
        conn.execute("DELETE FROM team_plans")
        conn.execute("INSERT INTO team_plans VALUES(?,?,?,?)", (plan_id, now, now + seconds, json.dumps(
            {**inputs, "fingerprint": fingerprint, "content": content.decode("utf-8"),
             "owner_revision": owner_revision, "binding_snapshot": binding, "restart": card.get("restart", [])})))
    return {"plan_id": plan_id, "fingerprint": fingerprint, "expires_at": now + seconds, "card": card}


def plan_choices(access, asked, *, checked=None):
    """``plan_team`` for a team a person put together (``asked``: ``{"choices", "team_id"}``): the same gate, clearing
    and refusals, then ``ChoicesRefused`` for what the computer can't take. The card is ``make``'s, and the plan
    is kept as long as a run may last: such a card takes a while to read. Beside other teams ``_ready_beside``'s refusals
    follow, and the card has ``_restarts``."""
    from ..commands.operator_check import operator_checked
    from ..commands.owner_stdio import ADMISSION_SECONDS
    from ..team_choices import starts_beside
    from .owner_setup import managed_setup
    operator_checked(access.root, checked)
    package = managed_setup(access.root)
    beside = starts_beside(asked["choices"])
    with _planning(access.root):
        under = _admitted(access, package, _clear(access, package.installation), beside=beside)
        content, inputs = _choice_inputs(access, package, asked)
        card = inputs["card"]
        if beside:
            _ready_beside(access, package, inputs, content)
            card = {**card, **_restarts(access, package, inputs)}
        return {**_keep_plan(access, content, inputs, card, *under, ADMISSION_SECONDS),
                "team": inputs["fleet"], "project": (inputs["project"] or {}).get("name")}


def discard_plan(access, plan_id):
    """Forget a plan its card never started: only that plan's row, so a newer plan stays. Best effort: a
    row left behind lapses at its expiry and starts nothing."""
    try:
        with access._connection(write=True) as conn:
            if "team_plans" in _names(conn):
                conn.execute("DELETE FROM team_plans WHERE plan_id=?", (plan_id,))
    except Exception:
        pass


def _started_before(access, plan_id, plan_fingerprint):
    """The ids of the start this very plan became, or None. A start that was cleared doesn't count."""
    with access._connection() as conn:
        return next(({"plan_id": plan_id, "request_id": start["request_id"]} for start in _starts(conn)
                     if start["plan_id"] == plan_id and start["state"] != "cleared"
                     and start["payload"]["plan_fingerprint"] == plan_fingerprint), None)


def start_team(access, plan_id, plan_fingerprint, goal, name, project, asked=None):
    """The start, after the card's yes under ``name`` (the messages mark): the kept plan, unexpired,
    with that fingerprint, that goal (None for a start with none) and ``project`` (the plan's project
    name) and unchanged inputs; then
    the addition's order (the update record, this start's row, the team file, the render checked against the plan, the project repository,
    dispatch, the row marked dispatched); then the computer's own finish. Returns the ids at once and
    never waits for the updater. Once dispatched, the start happened: nothing after it is a refusal.

    A plan that lapsed or changed refuses ``preview_lapsed``, as does one made under another connection of
    this computer (read again in the write that stores the start's row, and right before dispatch), a render that differs from it, a
    project name that is not the plan's and a project repository taken since the plan. A computer that
    cannot make the repository (git or the folder failing) refuses ``project_unavailable``. Either clears
    the addition, so nothing is left but the cleared start's row.

    ``asked`` is what ``plan_choices`` planned, with ``project`` None for a team without one. Its yes given a
    second time answers with the ids of the start it already became. Beside other teams everything that would stop it is
    looked at once more, and it is ``preview_lapsed`` when a bot restarts by now that the card didn't name.
    """
    from ..commands import operator_context
    from ..commands.host_owner_setup import start_finish
    from ..git_update import AdditionLapsed, UpdateBusyError, UpdateError, start_addition
    from ..paths import Paths
    from .owner_setup import _uuid, managed_setup, messages_shape
    from ..config import PROJECT_NAME_RE
    from ..published_state import ChangesNotLive
    from ..team_choices import ChoicesRefused, starts_beside
    from .starter_team import first_team_source
    from .team_projects import all_named
    root = access.root
    operator_context.require_operator_context(root)
    if not (asked and project is None) and (not isinstance(project, str) or not PROJECT_NAME_RE.fullmatch(project)):
        raise AccessDenied("setup_denied")
    if not messages_shape({"alias": name}) or not _uuid(plan_id):
        raise AccessDenied("setup_denied")
    if asked and (before := _started_before(access, plan_id, plan_fingerprint)):
        return before
    package = managed_setup(root)
    with access._connection() as conn:
        row = (conn.execute("SELECT * FROM team_plans WHERE plan_id=?", (plan_id,)).fetchone()
               if "team_plans" in _names(conn) else None)
        now = access._now()
    plan = json.loads(row["payload"]) if row is not None and row["created_at"] <= now < row["expires_at"] else None
    if (plan is None or plan["fingerprint"] != plan_fingerprint or plan["goal"] != goal
            or {key: plan[key] for key in ("choices", "team_id") if key in plan} != (asked or {})):
        raise AccessDenied("preview_lapsed")
    planned = plan.get("project")  # read only after the fingerprint check: a plan from before has no name
    if (planned["name"] if isinstance(planned, dict) else None) != project:
        raise AccessDenied("preview_lapsed")
    beside = asked is not None and starts_beside(asked["choices"])
    under = _admitted(access, package, _clear(access, package.installation), beside=beside)
    if under != (plan.get("owner_revision"), plan.get("binding_snapshot")):
        raise AccessDenied("preview_lapsed")
    try:
        if asked:
            content, inputs = _choice_inputs(access, package, asked)
        else:
            content, inputs = _inputs(access, package, goal, project, _project(project))
    except ChoicesRefused:  # what the plan could take, this computer no longer can
        raise AccessDenied("preview_lapsed") from None
    except AccessDenied as exc:  # taken since the plan: the plan no longer holds
        raise AccessDenied("preview_lapsed" if exc.code == "project_exists" else exc.code) from None
    if _fingerprint(inputs) != plan["fingerprint"]:  # the inputs bind the team file's sha256 too
        raise AccessDenied("preview_lapsed")
    if beside:
        _ready_beside(access, package, inputs, content, live=False)  # the addition looks at what isn't live, under its lock
    start = {"plan_fingerprint": plan_fingerprint, "fleet": inputs.get("fleet", first_team_source()["fleet"]),
             "path": inputs["path"], "sha256": inputs["sha256"], "goal": goal, "alias": name,
             "project": None if project is None else {"name": project, "path": _shown_path(project)},
             "binding_snapshot": under[1], "owner_revision": under[0],
             **({"team_id": asked["team_id"], "mission": inputs["mission"]} if asked else {}),
             **({"answers": True} if inputs.get("card", {}).get("answers") is True else {}),
             **({"beside": True} if beside else {})}
    request = []

    def stands(conn):
        if access.connected().standing(conn) != under:
            raise AccessDenied("preview_lapsed")

    def recorded(record):
        # This start's row, under the record's request id, before any team file.
        request.append(record["request_id"])
        with access._connection(write=True) as conn:
            stands(conn)
            conn.execute(_PLANS)
            conn.execute(_STARTS)
            conn.execute("DELETE FROM team_plans WHERE plan_id=?", (plan_id,))
            conn.execute("INSERT INTO team_starts VALUES(?,?,?,?,?)",
                         (record["request_id"], plan_id, access._now(), "prepared", json.dumps(start)))

    def checked():
        if beside:
            all_named(access, package, start["fleet"], plan["restart"])
        if project is not None:
            _make_project(Path(inputs["project"]["path"]), project)
        with access._connection() as conn:
            stands(conn)
    try:
        dispatched = start_addition(package.installation, files={inputs["path"]: content},
                                    previous_config=inputs["config"], settings=inputs["settings"],
                                    package=package, recorded=recorded, checked=checked)
    except BaseException as exc:
        if request:
            _cleared(access, package.installation, request[0])
        # Any other refusal of the addition (a pending update lost to another device, a team file
        # already there) is an update in the way: ``busy``. Listed last, so the specific ones win.
        refusal = {ProjectTaken: "preview_lapsed", ProjectUnavailable: "project_unavailable",
                   AdditionLapsed: "preview_lapsed", ChangesNotLive: "unpublished_changes", UpdateBusyError: "busy",
                   UpdateError: "busy"}
        code = next((code for kind, code in refusal.items() if isinstance(exc, kind)), None)
        if code is not None:
            raise AccessDenied(code) from None
        raise
    record = dispatched["update"]
    try:
        _mark(access, record["request_id"], "dispatched")
    except Exception:
        pass  # Handed over all the same: a row left prepared reads as handed once its team is committed.
    start_finish(Paths(root, package=package), access, StartCard(access, plan_id, record["request_id"], start),
                 {"state": "launch_handoff", "generation": plan_id, "request_id": record["request_id"],
                  "config_fingerprint": record["config_fingerprint"], "source_revision": record["target"]})
    return {"plan_id": plan_id, "request_id": record["request_id"],
            "config_fingerprint": record["config_fingerprint"], "target": record["target"]}


def _mark(access, request_id, state):
    """Move a start on from ``prepared``; a start never moves back."""
    with access._connection(write=True) as conn:
        if "team_starts" in _names(conn):
            conn.execute("UPDATE team_starts SET state=? WHERE request_id=? AND state='prepared'", (state, request_id))


def _cleared(access, installation, request_id):
    """After a start that did not finish its order: mark it cleared when its addition is gone. Best effort:
    a start whose addition still stands keeps its row as it is."""
    from ..git_update import read_update
    try:
        record = read_update(installation)
        if record is None or record.get("request_id") != request_id:
            _mark(access, request_id, "cleared")
    except Exception:
        pass


class StartCard:
    """A team start as the setup finish reads it (``host_owner_setup._card_messages``): the card's name
    and team, and the start's row, where the finish keeps its record (``messages``) and who finishes
    (``finish``) beside the start's own fields, which it never changes."""

    def __init__(self, access, plan_id, request_id, start):
        self.access, self.plan_id, self.request_id, self.start = access, plan_id, request_id, start
        self.fleet, self.alias = start["fleet"], start["alias"]
        #: Whether this start's own card said that the person may answer the bots' questions.
        self.answers = start.get("answers") is True
        #: Whether the page asked in the form that also starts a team beside others: then its person keeps their name.
        self.beside = start.get("beside") is True

    @staticmethod
    def schema(conn):
        """A team start reads no setup tables."""

    def payload(self, conn):
        row = (conn.execute("SELECT payload FROM team_starts WHERE request_id=?", (self.request_id,)).fetchone()
               if "team_starts" in _names(conn) else None)
        if row is None:
            raise AccessUnavailable("the team start is not recorded")
        return json.loads(row["payload"])

    def save(self, conn, payload):
        conn.execute("UPDATE team_starts SET payload=? WHERE request_id=?", (json.dumps(payload), self.request_id))

    def stands(self, conn):
        """None while the owner and the workspace binding are the ones the card was approved under; else ``stale``."""
        try:
            now = self.access.connected().standing(conn)
        except AccessDenied:
            return "stale"
        return None if now == (self.start["owner_revision"], self.start["binding_snapshot"]) else "stale"

    def committed(self, installation):
        """Whether the committed configuration has this team from the start's own team file; None when it
        cannot be read."""
        from ..active_config import read_current_config
        from ..config_plan import PlanError
        try:
            team = read_current_config(self.access.root, installation=installation)["fleets"].get(self.fleet)
        except (PlanError, OSError, ValueError, KeyError, TypeError):
            return None
        return team is not None and team["manifest"] == self.start["path"]

    def check_frozen(self, record, text):
        """The addition's frozen team file is exactly the card's, carrying ``text``; AccessDenied otherwise."""
        from ..config_plan import read_rendered
        from .starter_team import written_goal
        rendered = read_rendered(self.access.root, record["config_fingerprint"])
        sources = rendered.effects.get("fleet_sources")
        if (rendered.revision != record["target"] or rendered.fleets != (self.fleet,)
                or not isinstance(sources, dict) or set(sources) != {self.fleet}):
            raise AccessDenied("setup_original_operation_changed")
        path, content = rendered.frozen_input(sources[self.fleet]["fleet"], required=True)
        if (str(path) != self.start["path"] or _digest(content) != self.start["sha256"]
                or written_goal(content) != text):
            raise AccessDenied("setup_original_operation_changed")


def named_start(access, values):
    """The team start a finish's binding names (plan id, request id, configuration, revision), or None."""
    from ..standalone.installation import InstallationError, _setup_binding
    try:
        plan_id, request_id = _setup_binding(list(values))[:2]
    except (InstallationError, TypeError):
        return None
    if not os.path.lexists(access.path):
        return None
    with access._connection() as conn:
        row = (conn.execute("SELECT payload FROM team_starts WHERE request_id=? AND plan_id=?",
                            (request_id, plan_id)).fetchone() if "team_starts" in _names(conn) else None)
    return None if row is None else StartCard(access, plan_id, request_id, json.loads(row["payload"]))


def finish_waits(access, installation, state):
    """Whether ``state`` (``team_state``'s) is a start that still waits for its finish: not one whose owner
    or workspace link changed since its card, or whose team now comes from another team file, which no
    finish can take up again. A configuration that cannot be read keeps it waiting."""
    if state["state"] not in ("goal_unsent", "unfinished"):
        return False
    card = recorded_start(access, state["request_id"])
    if card is None:
        return True
    with access._connection() as conn:
        if card.stands(conn) is not None:
            return False
    return card.committed(installation) is not False


def goalless_start(access, fleet):
    """The newest start of team ``fleet`` that was not cleared, if it carried no goal: its request id,
    its finish's record (``messages``: the person, the team's and the lead's ids) and its lead's
    recorded opening (``message open``), else None. None too when that team has no start here (another
    team, or one started another way) or its start carried a goal. Reads only."""
    if not access.path.exists():
        return None
    with access._connection() as conn:
        for start in _starts(conn):
            if start["state"] == "cleared" or start["payload"].get("fleet") != fleet:
                continue
            payload = start["payload"]
            if "goal" not in payload or payload["goal"] is not None:
                return None
            return {"request_id": start["request_id"], "messages": payload.get("messages"),
                    "opening": payload.get("opening")}
    return None


def record_opening(access, request_id, opening):
    """Record the lead's opening (``{"request_id", "message_id"}``) beside the team start it greets, so a
    second opening is refused even when its request receipt is gone. The same opening again is no
    change; another raises AccessDenied (``already_opened``)."""
    with access._connection(write=True) as conn:
        row = (conn.execute("SELECT payload FROM team_starts WHERE request_id=?", (request_id,)).fetchone()
               if "team_starts" in _names(conn) else None)
        if row is None:
            raise AccessUnavailable("the team start is not recorded")
        payload = json.loads(row["payload"])
        if payload.get("opening") not in (None, opening):
            raise AccessDenied("already_opened")
        conn.execute("UPDATE team_starts SET payload=? WHERE request_id=?",
                     (json.dumps({**payload, "opening": opening}), request_id))


def allowed_starts(access):
    """What the rows keep of the team starts here that this computer's owner approved, under this pairing or an earlier one
    of theirs, and whose finish let them and the team write to each other. The newest first."""
    if not os.path.lexists(access.path):
        return []
    with access._connection() as conn:
        own, starts = access._own_revisions(conn), [start["payload"] for start in _starts(conn)]
    return [start for start in starts if type(start.get("owner_revision")) is int and start["owner_revision"] in own
            and isinstance(start.get("messages"), dict) and start["messages"].get("state") == "allowed"
            and isinstance(start["messages"].get("alias"), str)]


def own_names(access):
    """``{alias: actor uid}``: the names recorded here that are this owner's already. One counts when a start of theirs
    finished under it (``allowed_starts``), the records still give it the very id that start's rights are for, and they
    first heard of it in that start's own team. What can't be read or told leaves every name out."""
    from contextlib import closing
    from .db import connect_ro, db_file
    from .identity import lookup
    from .schema_state import require_current_schema
    own = {}
    try:
        with closing(connect_ro(db_file(access.root))) as conn:
            conn.execute("BEGIN")
            require_current_schema(conn)
            for start in allowed_starts(access):
                given = start["messages"]
                alias, uid = given["alias"], given.get("actor_uid")
                if isinstance(uid, str) and lookup(conn, "actor", alias) == uid and conn.execute(
                        "SELECT 1 FROM events WHERE kind='system' AND event='operator_first_seen' "
                        "AND subject_uid=? AND fleet_uid=?", (uid, given.get("fleet_uid"))).fetchone():
                    own[alias] = uid
    except Exception:
        return {}
    return own


def recorded_start(access, request_id):
    """The team start recorded under ``request_id`` (``team_state``'s), as its finish reads it, or None."""
    with access._connection() as conn:
        row = (conn.execute("SELECT plan_id, payload FROM team_starts WHERE request_id=?", (request_id,)).fetchone()
               if "team_starts" in _names(conn) else None)
    return None if row is None else StartCard(access, row["plan_id"], request_id, json.loads(row["payload"]))


def _handed(start, record, fleets):
    """Whether a start's addition was handed to the updater. While the update record names the start,
    its record decides (dispatched or not). Once a later record replaced it, its row's mark does, or
    its team in the committed configuration: an addition that was never dispatched commits nothing,
    and one marked cleared never ran."""
    if record is not None and record.get("request_id") == start["request_id"]:
        return record.get("job_dispatch") is not None
    return start["state"] == "dispatched" or start["state"] == "prepared" and start["payload"]["fleet"] in fleets


def _committed(root, installation, unread=frozenset()):
    """The committed configuration's teams, or what the caller passes as ``unread`` (no team, unless it
    says otherwise) when it cannot be read."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    try:
        return set(read_current_config(root, installation=installation)["fleets"])
    except (PlanError, OSError, ValueError, KeyError, TypeError):
        return unread


def _bots_down(root, installation, fleet, found):
    """Which bots the committed team has are among those ``found`` down: the folder of one that left the team
    may still be there. None when nobody has looked, or nobody can say."""
    if found is None:
        return None
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    try:
        bots = read_current_config(root, installation=installation)["identities"]["fleets"][fleet]["bots"]
    except (PlanError, OSError, ValueError, KeyError, TypeError):
        return None
    return sorted(set(found) & set(bots))


def team_added(root, installation, record):
    """``start_state``'s marker: the newer setup's team start added this computer's team. Reads only.

    True with no team approval or Launch of today's guide retained, and either the update record is
    a start's addition handed to the updater (in flight, failed or done), or the committed
    configuration lists a team that a handed start named (others may have been added since, at the
    terminal). An addition never handed to the
    updater never counts. Anything unreadable is False.
    """
    from .owner_access import OwnerAccess
    from .provider_signin import team_retained
    access = OwnerAccess(root)
    try:
        if not os.path.lexists(access.path):
            return False
        with access._connection() as conn:
            if team_retained(access, conn):
                return False
            starts = _starts(conn)
        if not starts:
            return False
        fleets = _committed(root, installation)
        handed = [start for start in starts if _handed(start, record, fleets)]
        if record is not None and record.get("addition_scope") is not None and any(
                start["request_id"] == record["request_id"] for start in handed):
            return True
        return not fleets.isdisjoint(start["payload"]["fleet"] for start in handed)
    except (AccessDenied, AccessUnavailable, OSError, ValueError, KeyError, TypeError):
        return False


def _at_rest(installation, record):
    """Whether nobody works on this unfinished update now. Somebody does while the update lock is held, or
    when the record moved on meanwhile; a lock that cannot be read says nothing, so it counts as held."""
    from ..git_update import read_update
    from .owner_setup import lease_held
    return (lease_held(Path(installation.data_root) / "state/update.lock") is False
            and read_update(installation) == record)


def _job_over(installation, record):
    """Whether the updater's job, handed an update that is unfinished and at rest, is seen to be over.

    A restart of the computer ends every job. Without one, nothing tells a job that is about to come from one
    that never will, between the hand-over and the job's first look at the record; a job that began is asked
    for by its process. Whatever cannot be read is not seen, so it is not over."""
    from ..git_update import _status_now
    if record.get("job_outcome"):
        return True
    pending = record["job_dispatch"]["state"] == "pending"
    last = (record.get("job_clock") or {}).get("pending_at" if pending else "entered_at")
    # The clock that also counts while the computer sleeps, where there is one.
    up = time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))
    if last is not None and last < time.time() - up - 1:  # the record's clock is in whole seconds
        return True
    return not pending and "stopped" in _status_now(installation, record)


#: What ``none`` says after a start that was never handed to the updater, and ``failed`` after one whose job is over.
NEVER_BEGAN = "The last start stopped before anything began. Nothing of it is running. Start the team again."
JOB_OVER = "This team's start stopped and gave no reason. It can go on from where it was."
#: ``failed`` for a prepared start that clearing cannot take back: the record it replaced was not kept.
ONLY_CONTINUES = ("This team's start stopped before anything began. "
                  "On the computer, claudlobby host update continue goes on with it.")


def _failed(request_id, line, *, bots=(), **more):
    return {"state": "failed", "request_id": request_id, **more, "line": line, "bots": list(bots)}


def _bots_not_back(record, fleet):
    """The team's bots that this start tried and recorded as not brought up: each one's name, and why in one fixed
    word. The record's own text for it can hold a path, so it is never given out here."""
    from ..claude_signin import refused_session, signed_out

    def refused(folder):  # by Claude, in the session this start began, and no other sign-in was saved since
        newest, saved_since = refused_session(folder)
        return newest and not saved_since and signed_out(folder) is not None
    bots = []
    for item in (record.get("consumers") or {}).values():
        intent = item.get("intent") or {}
        declaration, binding = intent.get("declaration") or {}, intent.get("bot_binding")
        if "restore_error" not in item or not binding or declaration.get("fleet") != fleet:
            continue
        restore = item.get("restore")  # "pending" once the bot was started
        why = ("waits_at_a_question" if item.get("first_use") else
               "signed_out" if restore == "pending" and refused(Path(binding[0])) else
               "not_started" if restore != "done" else "other")
        bots.append({"name": declaration.get("bot") or Path(binding[0]).name, "why": why})
    return sorted(bots, key=lambda bot: bot["name"])


def team_state(access, installation, live=None, *, team_id=None):
    """The parts read's ``team.start``: where a team start on this computer stands. Reads only. It is the newest one that
    counts, or with ``team_id`` the newest of that very team.

    ``none``, with a ``line`` when the last start stopped before it was handed to the updater (the next
    plan clears it); ``planning`` while a plan is being made; ``planned`` while an unexpired plan is kept
    and nothing started; ``launching`` while a start is prepared, and from dispatch until the team runs
    and its finish settles (the update in flight, or the finish running); ``goal_unsent`` when the team
    runs and no finish is running or settled (the team run's finish sends it), or ``unfinished`` for a
    start with no goal (the same finish, which sends nothing); ``failed`` with core's line and the request
    id, also once a start's job is seen to be over, and with ``kept_file`` when all that is left of the
    start is a team file the person had changed (a team run with ``again`` passes over it), and always with
    ``bots``, those that did not come up (``_bots_not_back``); ``running``
    once the finish settled, with its goal's state. A start cleared before it was handed to the updater
    reads as nothing started, and so does a handed start whose team is no longer in the committed
    configuration (removed or replaced since): it is over, and an older start is read.

    Raises when it cannot tell, and never answers ``none`` for that: the run that starts a team and a
    project change act on this answer. The parts read shows it as ``unknown``.

    ``running`` says the start finished, not that its team runs now. With ``live`` (a team's liveness
    by its fleet, ``sampler.team_live``) it also carries ``live``: ``up``, ``down``, ``sampling`` or
    ``unknown`` (no live poll); the parts view says Running only for ``up``. ``down`` beside it names the
    team's bots that were found down, also while others are up; None when nobody can say. ``live`` counts
    every bot folder of the team, ``down`` only the bots the team has now.
    """
    from ..active_config import config_absent
    from ..git_update import (UpdateStore, _unfinished_text, healthy_done, never_dispatched_start, read_update,
                              unfinalized_addition)
    from ..commands.host_owner_setup import _unsettled, card_answer, finish_running
    from .starter_team import _plain_home
    root = access.root
    try:
        record = read_update(installation)
    except FileNotFoundError:
        record = None
    with access._connection() as conn:
        starts = [start for start in _starts(conn) if team_id is None or start["payload"].get("team_id") == team_id]
        plans = (conn.execute("SELECT expires_at FROM team_plans").fetchall()
                 if "team_plans" in _names(conn) else [])
        now = access._now()
    configured = _committed(root, installation, unread=None)
    fleets = configured or frozenset()
    never_began = {}
    for start in starts:
        request_id, value = start["request_id"], start["payload"]
        ours = record is not None and record.get("request_id") == request_id
        never_handed = ours and record.get("job_dispatch") is None
        if start["state"] != "cleared" and not never_handed and (aside := _kept_file(start)) is not None:
            kept = _plain_home(str(aside))
            return _failed(request_id, f"The team file was changed after its start stopped; it was kept at {kept}.",
                           kept_file=kept)
        if ours:
            if never_handed:
                if not _at_rest(installation, record):
                    return {"state": "launching", "request_id": request_id}
                if not unfinalized_addition(record) and not never_dispatched_start(UpdateStore(installation), record):
                    return _failed(request_id, ONLY_CONTINUES)
                never_began = {"line": NEVER_BEGAN}
                continue  # never handed over: the next plan clears it
            if not healthy_done(record):
                if record["phase"] != "done" and record.get("stage_error") is None:
                    if _at_rest(installation, record) and _job_over(installation, record):
                        return _failed(request_id, JOB_OVER, bots=_bots_not_back(record, value["fleet"]))
                    return {"state": "launching", "request_id": request_id}
                return _failed(request_id, _unfinished_text(root, record, None),
                               bots=_bots_not_back(record, value["fleet"]))
        elif not _handed(start, record, fleets):
            if start["state"] == "prepared" and configured is None and not config_absent(root):
                raise AccessUnavailable("only the configuration says whether this start was handed over")
            continue
        if configured is not None and value["fleet"] not in configured:
            continue  # its team left the committed configuration: this start is over
        messages = value.get("messages")
        if messages is not None and not _unsettled(messages):
            answer = card_answer(access, StartCard(access, start["plan_id"], request_id, value), messages)
            running = {"state": "running", "request_id": request_id, "goal": answer.get("goal", {})}
            if live is None:
                return running
            seen = live(value["fleet"])
            if seen is None:
                return {**running, "live": "unknown", "down": None}
            return {**running, "live": seen["live"], "down": _bots_down(root, installation, value["fleet"], seen["down"])}
        if finish_running(root, request_id) or finish_running(root, request_id, "alive"):
            return {"state": "launching", "request_id": request_id}
        # A start with no goal has no goal to send: its finish only lets the person and the team message
        # each other (``unfinished``), which the team run with no goal finishes too.
        return {"state": "unfinished" if value.get("goal") is None else "goal_unsent", "request_id": request_id}
    if any(now < row["expires_at"] for row in plans):
        return {"state": "planned"}
    return {"state": "planning"} if _planning_now(root) else {"state": "none", **never_began}
