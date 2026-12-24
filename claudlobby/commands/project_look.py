"""`claudlobby project look`: what a folder on this computer is, before a team gets a copy of it."""

import os
import sys

from ..command_result import CommandFailure, CommandOutput

_CODES = {"not_found": "not_found", "blocked": "unavailable", "no_answer": "timeout", "no_git": "unavailable"}
_WHY = {"key": "key file", "not_in_git": "git doesn't know it", "ignored": "left out by .gitignore", "cache": "cache"}
_ALLOW = ("If this computer asks whether your terminal may read the folder, allow it. On a Mac you can also allow it in "
          "System Settings, Privacy & Security, Files and Folders.")


def _teams(args):
    """The folders teams work in today, and whether that could be read."""
    from ..directory import published_directory

    try:
        directory = published_directory(args.root)
        taken = [(context.fleet.name, project.directory) for context in directory.contexts
                 for project in context.fleet.projects.values() if project.directory]
        directory.check()
    except CommandFailure:
        return [], False
    return taken, True


def _size(count):
    return f"{count / 1_000_000:,.0f} MB" if count >= 1_000_000 else "less than 1 MB"


def _lines(found):
    if found["kind"] == "git":
        what = f"Git project, branch {found['branch']}, " + ("with" if found["history"] else "without") + " its history."
    else:
        what = "Folder without git."
    bots = "1 bot" if found["bots"] == 1 else f"{found['bots']} bots"
    yield f"{what} {found['files']:,} files; {_size(found['bytes_for_all'])} for {bots} and the shared copy."
    if found["stays_behind"]:
        yield "Stays behind:"
        yield from (f"  {row['name']}  ({_WHY[row['why']]})" for row in found["stays_behind"])
        if more := found["stays_behind_count"] - len(found["stays_behind"]):
            yield f"  and {more} more"
    if found["maybe_keys"]:
        yield "May hold a key, and would be copied:"
        yield from (f"  {name}" for name in found["maybe_keys"])
        if more := found["maybe_keys_count"] - len(found["maybe_keys"]):
            yield f"  and {more} more"
    yield "We look for key files by name. A key written inside another file is not found."
    if not found["teams_checked"]:
        yield "Couldn't check whether another team already works on this folder."


def dispatch(args):
    from .. import git_projects, project_folder
    from ..context import resolve_paths
    from ..operator_protocol import require_operator

    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no projects")
    require_operator()
    if not 1 <= args.bots <= 100:
        raise CommandFailure("invalid_argument", "--bots takes 1 to 100")
    paths = resolve_paths(root=args.root)
    private = [paths.root, os.path.expanduser(f"~/{git_projects.PROJECTS_FOLDER}")]
    if paths.package.installation is not None:
        private.append(paths.package.installation.directory)
    taken, checked = _teams(args)
    # Only here does a relative path mean something: the folder the person's terminal is in.
    folder = args.folder if args.folder.startswith(("/", "~")) else os.path.join(os.getcwd(), args.folder)
    try:
        found = project_folder.look(folder, history=not args.without_history, bots=args.bots, taken=taken,
                                    private=[str(entry) for entry in private])
    except project_folder.FolderRefused as refused:
        # Somebody at this computer's terminal already ran the command a refusal would name.
        here = refused.reason == "blocked" and sys.stdin.isatty()
        message = project_folder.SENTENCES["blocked"] + " " + _ALLOW if here else str(refused)
        raise CommandFailure(_CODES.get(refused.reason, "conflict"), message,
                             data={**refused.answer, "message": message}) from None
    found["teams_checked"] = checked
    return CommandOutput(found, lines=tuple(_lines(found)))
