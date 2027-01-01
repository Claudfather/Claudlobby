"""`claudlobby project bring-back` and `project take-latest`: the team's result, and the person's newer files.

Both show first what would happen and change nothing. The same command with ``--yes REVIEW`` then does exactly that.
"""

import os

from ..command_result import CommandFailure, CommandOutput
from ..project_folder_scan import named
from .project_look import _CODES, _WHY, _listed


def _changes(rows, titles):
    for key, title in titles.items():
        yield from _listed(title, rows[key]["names"], rows[key]["count"])


def _names(some):
    return named(some["names"], some["count"])


def _result_card(name, found):
    if found["state"] == "nothing_new":
        yield f"The team has nothing new in {name} for you."
    else:
        if found["state"] == "made":
            yield f"Your result is in the new folder \"{found['result']}\", beside {found['beside']}. Open it there."
        else:
            yield f"You get a new folder beside {found['beside']}: \"{found['result']}\", {found['files']:,} files."
        yield f"{found['beside']} itself isn't changed."
        yield from _changes(found, {"added": "New from the team:", "changed": "Changed by the team:",
                                    "removed": "Taken out by the team:"})
    if found["waits"]:
        yield "Your own latest isn't in it yet: it waits as a branch until the team's lead combines it."
    if found["state"] == "nothing_new":
        return
    if found["behind"]["count"]:
        one = found["behind"]["count"] == 1
        yield (f"Your {_names(found['behind'])} {'is' if one else 'are'}n't in it. Copy {'it' if one else 'them'} over "
               f"yourself if the project needs {'it' if one else 'them'} to run.")
    if found["caches"]:
        yield "Caches such as node_modules are left out; the project makes them again."
    if found["runs"]["count"]:
        yield f"These can run something by themselves when a program opens the folder: {_names(found['runs'])}."
    yield f"If you go on working in the new folder: the team still takes your latest from {found['beside']}."
    if found["pull"]:
        when = "you" if found["state"] == "made" else "once the folder is there, you"
        yield f"If you use git: {when} can take it all over with this line, run in {found['beside']}:"
        yield f"  {found['pull']}"
        if found["both"]["count"]:
            yield f"  You and the team changed the same places: {_names(found['both'])}. Git will ask you to combine them."
    elif found["no_pull"]:
        yield f"If you use git: {found['no_pull']}"


def _latest_card(name, found):
    team = found["team"]
    if found["state"] == "nothing_new":
        yield f"The team has your latest of {name} already."
        return
    if team["conflicts"]["count"]:
        yield f"You and the team changed the same places: {_names(team['conflicts'])}."
        if found["state"] == "waits":
            yield "The team's version stays as it was, and your latest waits beside it."
            yield f"Tell the team's lead: \"Combine the branch {found['waits_as']} with main.\""
        else:
            yield ("The team's version would stay as it is, and your latest would wait beside it until the team's lead "
                   "combines both.")
    else:
        yield (f"The team's version of {name} has your latest now." if found["state"] == "given" else
               f"This is what your latest changes in the team's version of {name}.")
        yield from _changes(team, {"added": "New:", "changed": "Changed:", "removed": "Removed:"})
        yield "Work a bot hasn't handed in yet isn't touched."
    yield from _listed("Stays behind:", [f"{row['name']}  ({_WHY[row['why']]})" for row in found["stays_behind"]],
                       found["stays_behind_count"])
    done = found["state"] in ("given", "waits")
    yield from _listed(f"May hold a key, and {'was' if done else 'would be'} copied:", found["maybe_keys"], found["maybe_keys_count"])
    yield "We look for key files by name. A key written inside another file is not found."


def dispatch(args):
    from .. import git_projects, project_folder, project_latest, project_result
    from ..context import resolve_paths
    from ..operator_protocol import require_operator

    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no projects")
    require_operator()
    paths = resolve_paths(root=args.root)
    private = [str(paths.root), os.path.expanduser(f"~/{git_projects.PROJECTS_FOLDER}")]
    if paths.package.installation is not None:
        private.append(str(paths.package.installation.directory))
    work, card = ((project_result.bring_back, _result_card) if args.public_command == "project.bring-back" else
                  (project_latest.take_latest, _latest_card))
    try:
        found = work(paths.root, args.project, expect=args.yes, private=private)
    except ValueError:
        raise CommandFailure("invalid_argument", "that is not a project's name") from None
    except git_projects.ProjectGitError as refused:
        code = {"not_from_folder": "not_found", "unavailable": "unavailable"}.get(refused.reason, "conflict")
        message = str(refused)
        if message.startswith("git "):  # which of git's steps it was helps nobody here
            message = "Claudlobby couldn't finish this in the team's version of the project. Try again."
        raise CommandFailure(code, message[0].upper() + message[1:],
                             data={"state": "refused", "reason": refused.reason}) from None
    except project_folder.FolderRefused as refused:
        message = str(refused) + (" Run the same command without --yes." if refused.reason == "moved_on" else "")
        raise CommandFailure(_CODES.get(refused.reason, "conflict"), message, data=refused.answer) from None
    lines = list(card(args.project, found))
    if found["state"] in ("ready", "fits", "conflict"):
        lines.append(f"Nothing has happened yet. To do it: claudlobby project {args.public_command.partition('.')[2]} "
                     f"{args.project} --yes {found['fingerprint']}")
    return CommandOutput(found, lines=tuple(lines))
