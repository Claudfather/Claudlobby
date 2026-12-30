"""Make the team's result a new folder beside the person's; the helper process of ``project_result``.

Standard library only, and run by its path, as ``project_folder_scan`` is. The person's folder is only read. The team's
version is copied into a repository of our own first, and every check looks at that copy.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys

_spec = importlib.util.spec_from_file_location(
    "project_folder_scan", os.path.join(os.path.dirname(os.path.abspath(__file__)), "project_folder_scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)
Refused, Git, folded = scan.Refused, scan.Git, scan.folded

#: Files and folders that programs read and run by themselves, once they are in a project.
_RUNS = {".githooks", ".husky", ".vscode", ".idea", ".zed", ".cursor", ".claude", ".codex", ".mcp.json", ".envrc",
         ".devcontainer", ".devcontainer.json", ".pre-commit-config.yaml", "lefthook.yml", ".lefthook.yml", ".gitattributes",
         ".gitconfig", ".lfsconfig"}
#: The hooks git runs while it pulls.
_PULL_HOOKS = ("post-merge", "reference-transaction", "post-index-change", "pre-auto-gc")
#: And these too when both sides have something new, so that pulling makes a commit.
_COMMIT_HOOKS = ("pre-merge-commit", "prepare-commit-msg", "commit-msg")
#: Settings that change where git writes when it merges.
_MOVES_FILES = ("merge.renames", "merge.directoryrenames", "merge.renamelimit", "diff.renames", "diff.renamelimit")
#: Settings of the person's project that can name a program or a further file of settings.
_NAMES_A_PROGRAM = ("core.hookspath", "core.editor", "core.fsmonitor", "core.attributesfile", "filter.", "merge.", "diff.", "gpg.", "hook.")
_NO_PROGRAM = ("gpg.format",)
#: No attribute changes a file of a folder that came without git: it goes back byte for byte.
_AS_IT_IS = b"* -text !eol -ident !working-tree-encoding !filter\n"


def _rows(git: Git, commit: str) -> dict[str, tuple[str, str, int]]:
    rows = {}
    for row in git.names("ls-tree", "-r", "-z", "-l", "--full-tree", commit):
        facts, name = row.split("\t", 1)
        mode, _, content, size = facts.split()
        rows[name] = mode, content, int(size) if size.isdigit() else 0
    return rows


def _storable(name: str) -> bool:
    try:
        parts = os.fsencode(name).decode("utf-8").split("/")
    except UnicodeDecodeError:
        return False
    # A Mac passes over characters nobody sees, and git calls this short name of `.git` unsafe too.
    seen = ["".join(char for char in part if char.isprintable()) for part in parts]
    return not (scan._astray(name) or scan._astray("/".join(seen)) or any(
        len(os.fsencode(part)) > 255 or part.lower() == "git~1" for part in parts))


def _check(git: Git, commit: str, rows: dict, history: bool) -> None:
    """What the look checks in a person's folder, on the team's version."""
    if bad := [name for name in rows if not _storable(name)]:
        raise Refused("team_names", bad)
    if inner := [name for name, (mode, _, _) in rows.items() if mode == "160000"]:
        raise Refused("team_inner_git", inner)
    try:
        scan._same_names(rows)
        scan._links(list(rows), {name: os.fsdecode(git.run("cat-file", "blob", content))
                                 for name, (mode, content, _) in rows.items() if mode == "120000"})
    except Refused as refused:
        raise Refused("team_" + refused.answer["reason"], refused.names) from None
    git.run("read-tree", commit)
    if history and scan._filtered(git, rows, "--cached"):  # plain files come back as they are, whatever they ask for
        raise Refused("team_filter")


def _in_the_way(root: str, written, removed, tracked) -> list[str]:
    """What stands in the folder where a merge would write, and isn't kept in git there."""
    found = []
    old = {folded(name): name for name in removed}
    for name in written:
        parts = name.split("/")
        for end in range(1, len(parts) + 1):
            part = "/".join(parts[:end])
            try:
                info = os.lstat(f"{root}/{part}")
            except (FileNotFoundError, NotADirectoryError):
                break
            if stat.S_ISDIR(info.st_mode):
                if end < len(parts):
                    continue
                inside = [os.path.relpath(f"{above}/{file}", root) for above, folders, files in os.walk(f"{root}/{part}")
                          for file in files + [folder for folder in folders if os.path.islink(f"{above}/{folder}")]]
                found.extend(name for name in inside if name not in tracked)
            elif part not in tracked:
                # A Mac shows `Readme.md` when asked for `README.md`: the same file, which the merge renames.
                before = old.get(folded(part))
                if before not in tracked or not os.path.samestat(info, os.lstat(f"{root}/{before}")):
                    found.append(part)
            break
    return list(dict.fromkeys(found))


def _own_ignores(git: Git, git_dir: str, home: str) -> None:
    """Add the person's own ignore lists to our repository's: git reads them in their folder too."""
    lists = set(scan.own_files(home, "ignore"))
    for path in (f"{home}/.gitconfig", *scan.own_files(home, "config"), f"{git_dir}/config"):
        if os.path.isfile(path):
            includes = "--includes" if path != f"{git_dir}/config" else "--no-includes"
            named = git._done(["config", "--file", path, includes, "-z", "--type=path", "--get-all", "core.excludesfile"],
                              {**git.plain, "HOME": home}, "/", fine=(1,))
            lists.update(os.fsdecode(name) for name in named.split(b"\0") if name)
    for path in lists:
        if not os.path.lexists(path):
            continue
        path = os.path.realpath(path)
        if not scan._readable(os.stat(path)):
            raise Refused("git_unsupported")
        with open(path, "rb") as mine, open(f"{git.dir}/info/exclude", "ab") as ours:
            ours.write(b"\n" + mine.read() + b"\n")


def _ignored(git: Git, names, root: str) -> set[str]:
    said = git._done(["check-ignore", "--no-index", "-z", "--stdin"], {**git.env, "GIT_WORK_TREE": root}, root, fine=(1,),
                     given=b"".join(os.fsencode(name) + b"\0" for name in names)) if names else b""
    return {os.fsdecode(name) for name in said.split(b"\0") if name}


def _uncovered(theirs: Git, root: str, there, tree: str, tracked, rules: str) -> list[str]:
    """What git leaves out of the person's project today and wouldn't after the merge to *tree*."""
    left_out = list(theirs.names("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"))
    os.mkdir(rules, 0o700)

    def rule(name: str, text: bytes) -> None:
        os.makedirs(os.path.dirname(f"{rules}/{name}"), exist_ok=True)
        with open(f"{rules}/{name}", "wb") as file:
            file.write(text)

    for name in there:  # their own lists that aren't in git stay, such as the one a cache folder makes for itself
        if name.split("/")[-1] == ".gitignore" and name not in tracked:
            rule(name, scan._regular(root, name) or b"")
    for name, (mode, content, _) in _rows(theirs, tree).items():
        if name.split("/")[-1] == ".gitignore" and mode != "120000" and _storable(name):
            rule(name, theirs.run("cat-file", "blob", content))
    for name in left_out:
        if name.endswith("/"):  # `node_modules/` as a rule means a folder, so it must be one
            os.makedirs(f"{rules}/{name}", exist_ok=True)
    covered = _ignored(theirs, left_out, rules)
    files = []
    for name in left_out:
        if name not in covered:
            # A folder may be left out only because each file in it is.
            files.extend([os.path.relpath(f"{above}/{file}", root) for above, _, inside in os.walk(f"{root}/{name}")
                          for file in inside] if name.endswith("/") else [name])
    covered = _ignored(theirs, files, rules)
    return [name for name in files if name not in covered]


def _settings(git: Git, path: str, home: str, root: str, seen: set) -> list[tuple[str, str]]:
    """Every setting in a file and in the files it includes, whatever their conditions. The text is read, never used."""
    path = os.path.realpath(path)
    # One of the project's own files may be the very one the team changes, or makes.
    if scan.within(path, root) and not scan.within(path, f"{root}/.git"):
        raise Refused("git_unsupported")
    if path in seen or not os.path.lexists(path):
        return []
    seen.add(path)
    if not scan._readable(os.stat(path)) or len(seen) > 50:
        raise Refused("git_unsupported")
    found = []
    for key, value in git.pairs(git._done(["config", "--file", path, "--no-includes", "-z", "--list"], git.plain, "/")):
        value = value or ""
        found.append((key, value))
        if key == "include.path" or key.startswith("includeif.") and key.endswith(".path"):
            found.extend(_settings(git, os.path.join(os.path.dirname(path), scan.tilde(value, home)), home, root, seen))
    return found


def _all_settings(git: Git, root: str, home: str) -> list[tuple[str, str]]:
    seen: set[str] = set()
    everybodys = {key: value for key, value in git.plain.items() if key != "GIT_CONFIG_NOSYSTEM"}
    said = git._done(["config", "--system", "--no-includes", "-z", "--list"], everybodys, "/", fine=(1, 128))
    found = [(key, value or "") for key, value in git.pairs(said)]
    for path in (f"{home}/.gitconfig", *scan.own_files(home, "config"), f"{root}/.git/config", f"{root}/.git/config.worktree"):
        found += _settings(git, path, home, root, seen)
    # What a pull does is then no longer what we ask git for below.
    if any(key == "pull.twohead" or key.startswith("branch.") and key.endswith(".mergeoptions") for key, _ in found):
        raise Refused("git_unsupported")
    return found


def _inside(value: str, root: str, home: str) -> list[str]:
    """The places in the project that a setting's text may mean."""
    places = [os.path.normpath(os.path.join(root, base, scan.tilde(value, home))) for base in ("", ".git")]
    return [os.path.relpath(place, os.path.realpath(root)) for place in {*places, *map(os.path.realpath, places)}
            if scan.within(place, root) and folded(place) != folded(root)]


def _runs(changed, settings=(), root: str = "", home: str = "") -> list[str]:
    """Files the team changed that can run something by themselves, or that the person's settings or hooks lead to."""
    names = {folded(name): name for name in changed}
    found = {name for name in changed if any(part.lower() in _RUNS for part in name.split("/"))}
    for key, value in settings:
        if key.startswith(_NAMES_A_PROGRAM) and key not in _NO_PROGRAM and key != "core.hookspath":
            for word in {value, *value.replace('"', " ").replace("'", " ").split()}:
                found.update(names[place] for place in map(folded, _inside(word, root, home)) if place in names)
    if root:
        # Also where a hook would only be once the team has added it.
        leads = {place for folder in _hook_folders(settings, root, home)
                 for path in (folder, *(f"{folder}/{name}" for name in _PULL_HOOKS + _COMMIT_HOOKS),
                              *([os.path.dirname(folder)] if os.path.basename(folder) == "_" else []))
                 for place in map(folded, _inside(path, root, home))}
        found.update(name for low, name in names.items() if any((low + "/").startswith(place + "/") for place in leads))
    return sorted(found)


def _hook_folders(settings, root: str, home: str) -> list[str]:
    return [f"{root}/.git/hooks", *(os.path.normpath(os.path.join(root, scan.tilde(value, home)))
                                    for key, value in settings if key == "core.hookspath" and value)]


def _hooks(settings, root: str, home: str, commits: bool) -> list[str]:
    """The person's own hooks that git would run while it pulls; with *commits*, while it makes a commit too."""
    found = set()
    for folder in _hook_folders(settings, root, home):
        for name in _PULL_HOOKS + (_COMMIT_HOOKS if commits else ()):
            path = f"{folder}/{name}"
            if not os.path.isfile(path) or not os.access(path, os.X_OK):
                continue
            with open(path, "rb") as file:
                text = file.read(2000)
            # Husky puts one of these there for every hook. It does something only when the project has that hook.
            if b'dirname' in text and b'/h"' in text and os.path.basename(folder) == "_" and not os.path.lexists(
                    os.path.join(os.path.dirname(folder), name)):
                continue
            found.add(name)
    return sorted(found)


def _their_side(git: Git, theirs: Git, root: str, home: str, team: dict) -> tuple[tuple | None, str | None]:
    """Why there can be no line for git already, or None and the commit the person is at.

    From here on *theirs* holds their new commits and borrows only from our copy, so it can write.
    """
    git_dir = f"{root}/.git"
    try:
        if not stat.S_ISDIR(os.lstat(git_dir).st_mode):
            return ("not_git", []), None
        if any(os.path.lexists(f"{git_dir}/{name}") for name in scan._BUSY):
            return ("busy", []), None
        scan._borrow(theirs, git_dir, home)
        branch, commit = scan._tip(git_dir)
        if scan.shown(branch) != team["branch"]:
            return ("other_branch", [team["branch"]]), None
        try:
            if theirs.run("rev-list", "--max-count=1", team["taken"], f"^{commit}"):
                return ("rewritten", []), None
        except Refused:  # it isn't there at all any more
            return ("rewritten", []), None
        if commit != team["taken"]:
            scan._pack(theirs, f"{commit}\n^{team['taken']}\n", theirs.env)
        theirs.borrow(git.dir)
        return None, commit
    except FileNotFoundError:
        return ("not_git", []), None
    except (Refused, OSError) as error:
        reason = error.answer["reason"] if isinstance(error, Refused) else None
        return (reason if reason == "no_branch" else "not_checked", []), None


def _why_not(theirs: Git, root: str, home: str, commit: str, main: str, rules: str) -> tuple[tuple | None, list[str]]:
    """Why the person shouldn't pull this into their project with git and the names it is about, or None when they can;
    and the files where git would ask them to combine both sides.

    git itself says what a pull would write, in a repository of our own: it follows folders that were renamed on one
    side. A person with settings for that gets the line only when it is harmless each way.
    """
    try:
        there = scan._walk(root)  # refuses what git would wait for
        _own_ignores(theirs, f"{root}/.git", home)
        settings = _all_settings(theirs, root, home)
        commits = bool(theirs.run("rev-list", "--max-count=1", commit, f"^{main}")) or any(
            key in ("merge.ff", "pull.ff") and value.lower() in ("false", "no", "off", "0") for key, value in settings)
        if names := _hooks(settings, root, home, commits):
            return ("hooks", names), []
        head = set(theirs.names("ls-tree", "-r", "-z", "--name-only", "--full-tree", commit))
        tracked = head & set(scan._index(theirs, f"{root}/.git") or ())
        theirs.run("read-tree", commit)
        with open(f"{theirs.dir}/HEAD", "w", encoding="ascii") as file:
            file.write(commit + "\n")
        seen, ways, conflicts = set(), [()], []
        if any(key in _MOVES_FILES for key, _ in settings):
            ways += [("-c", f"merge.{way}") for way in ("directoryRenames=true", "directoryRenames=false", "renames=false")]
        for how in ways:
            # By that word, not by the commit: git makes names such as `a~HEAD` of it when two files want one place.
            tree, clash = scan._merged(theirs, "HEAD", main, *how)
            conflicts = conflicts or clash
            if tree in seen:
                continue
            seen.add(tree)
            changes = theirs.changes(commit, tree)
            written, removed = [*changes["added"], *changes["changed"]], changes["removed"]
            if names := _in_the_way(root, written, removed, tracked):
                return ("in_the_way", names), []
            low = {folded(name) for name in tracked}
            new = [name for name in written if folded(name) not in low and _storable(name)]
            if names := sorted(_ignored(theirs, new, root)):
                return ("left_out", names), []
            if any(name.split("/")[-1] == ".gitignore" for name in (*written, *removed)):
                if names := _uncovered(theirs, root, there, tree, tracked, f"{rules}-{len(seen)}"):
                    return ("uncovers", names), []
            if names := _runs([*written, *removed], settings, root, home):
                return ("runs", names), []
    except (Refused, OSError):
        return ("not_checked", []), []
    return None, conflicts


def _build(git: Git, project: str, main: str, tree: str, rows: dict, history: bool) -> None:
    safe = ["-c", "core.protectHFS=true", "-c", "core.protectNTFS=true"]
    if history:
        object_format = "sha256" if len(main) == 64 else "sha1"
        git._done(["init", "-q", "--template=", "--initial-branch=main", f"--object-format={object_format}", project],
                  git.plain, "/")
        env = {**git.plain, **scan._BY, "GIT_DIR": f"{project}/.git", "GIT_WORK_TREE": project}
        scan._pack(git, main + "\n", env)
        git._done(["rev-list", "--objects", "--quiet", main], env, "/")
        git._done(["update-ref", "-m", "From the team", "refs/heads/main", main, ""], env, "/")
    else:
        os.mkdir(project)
        env = {**git.plain, "GIT_DIR": git.dir, "GIT_WORK_TREE": project}
        with open(f"{git.dir}/info/attributes", "wb") as file:
            file.write(_AS_IT_IS)
    git._done([*safe, "read-tree", tree], env, project)
    git._done([*safe, "checkout-index", "-a", "-u"], env, project)
    if set(scan._walk(project)) != set(rows):
        raise Refused("result_failed")
    if not history and scan._tree_of_files(git, project, list(rows)) != tree:
        raise Refused("result_failed")


def _publish(made: str, place: str) -> None:
    """Rename *made* to *place*, and never onto something that is there: rename alone would replace an empty folder."""
    libc = ctypes.CDLL(None, use_errno=True)
    names = os.fsencode(made), os.fsencode(place)
    try:
        if sys.platform == "darwin":
            failed = libc.renamex_np(*names, ctypes.c_uint(4))
        else:
            failed = libc.renameat2(-100, names[0], -100, names[1], ctypes.c_uint(1))
    except AttributeError:  # an older C library
        raise Refused("beside_unsupported") from None
    if failed:
        error = ctypes.get_errno()
        raise Refused("moved_on" if error == errno.EEXIST else "beside_unsupported" if error in (
            errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP) else "result_failed")


def _beside(error: OSError) -> Refused:
    """Why no folder can be made there."""
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return Refused("no_room_beside")
    return Refused("beside_blocked" if error.errno == errno.EPERM else
                   "not_found" if error.errno in (errno.ENOENT, errno.ENOTDIR) else "beside_closed")


def bring(asked: dict, opened) -> dict:
    """What the team's version would bring; with ``asked["expect"]`` it is made too, in ``asked["making"]`` first."""
    home, root, team, making = asked["home"], os.path.realpath(asked["path"]), asked["team"], asked.get("making")
    place = os.path.join(os.path.dirname(root), asked["name"])
    if scan.place(root, home, asked["private"]):
        raise Refused("leads_away")
    try:
        os.listdir(root)
        here = True
    except FileNotFoundError:
        here = False
    except OSError as error:
        raise Refused(scan.open_reason(error)) from None
    if making:
        try:
            os.mkdir(making, 0o700)
            with open(f"{making}/{os.path.basename(making)}", "x", encoding="ascii"):
                pass  # by this file the next run knows that the folder is ours
        except OSError as error:
            raise _beside(error) from None
    elif not os.path.isdir(os.path.dirname(root)):
        raise Refused("not_found")
    elif not os.access(os.path.dirname(root), os.W_OK | os.X_OK):
        raise Refused("beside_closed")
    opened()

    scratches = [os.path.join(asked["scratch"], name) for name in ("team", "theirs", "empty")]
    for folder in scratches:
        os.mkdir(folder, 0o700)
    git, theirs = Git(scratches[0], scratches[2]), Git(scratches[1], root)
    try:
        main, taken = scan._team_version(team), team["taken"]
        git.start("sha256" if len(main) == 64 else "sha1")
        git.borrow(team["shared"])
        need = 2 * (scan._objects(team["shared"]) + sum(size for _, _, size in _rows(git, main).values()))
        if any(shutil.disk_usage(folder).free < need for folder in (asked["scratch"], os.path.dirname(root))):
            raise Refused("no_room_beside")
        scan._pack(git, f"{main}\n{taken}\n", git.env)
        git.borrow()  # from here on everything is read from our copy
        git.run("rev-list", "--objects", "--quiet", main, taken)
        rows = _rows(git, main)
        _check(git, main, rows, team["history"])
        why, commit = _their_side(git, theirs, root, home, team) if team["history"] else (None, None)
        # What they pulled already isn't new to them, also before the team has taken it back.
        since = (theirs.run("merge-base", main, commit) if commit else git.run("merge-base", main, taken)).decode().strip()
        waits = bool(git.run("rev-list", "--max-count=1", taken, f"^{main}"))
        changes, tree, caches = git.changes(since, main), main, 0
        if not team["history"]:  # nothing in a plain folder told a bot to leave these out
            kept = {name: row for name, row in rows.items() if not _cached(name)}
            changes = {key: [name for name in names if not _cached(name)] for key, names in changes.items()}
            rows, caches = kept, len(rows) - len(kept)
            tree = scan._tree_of_rows(git, [(mode, content, name) for name, (mode, content, _) in rows.items()])
    except Refused as refused:
        unclear = refused.answer["reason"] in ("git_unreadable", "git_unsupported", "unreadable", "blocked", "not_here")
        raise Refused("team_unreadable") if unclear else refused from None

    known = {folded(part) for name in rows for part in _parts(name)}
    behind = [name for name in team["behind"] if here and folded(name.rstrip("/")) not in known
              and scan._real_folders(root, name.rstrip("/"), set()) and os.path.lexists(f"{root}/{name.rstrip('/')}")]
    changed = [name for names in changes.values() for name in names]
    pull, clash = why, []
    if commit:
        pull, clash = _why_not(theirs, root, home, commit, main, f"{asked['scratch']}/rules")
    answer = {"commit": main, "waits": waits, "files": len(rows), "behind": behind, "runs": _runs(changed),
              "caches": caches, "both": clash,
              "pull": pull and {"why": pull[0], **scan._some(pull[1])}, **changes}
    whole = json.dumps([place, taken, answer])
    answer["fingerprint"] = hashlib.sha256(whole.encode()).hexdigest()
    if making:
        if asked["expect"] != answer["fingerprint"]:
            raise Refused("moved_on")
        try:
            _build(git, f"{making}/project", main, tree, rows, team["history"])
        except (Refused, OSError) as failed:
            full = failed.answer["reason"] == "full" if isinstance(failed, Refused) else failed.errno == errno.ENOSPC
            raise Refused("full" if full else "result_failed") from None
        _publish(f"{making}/project", place)
    return {key: scan._some(value) if isinstance(value, list) else value for key, value in answer.items()}


def _cached(name: str) -> bool:
    return any(part in scan.CACHES for part in name.split("/"))


def _parts(name: str):
    parts = name.split("/")
    return ("/".join(parts[:end]) for end in range(1, len(parts) + 1))


if __name__ == "__main__":
    scan.main(bring)
