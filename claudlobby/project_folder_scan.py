"""Read one folder a person wants to give a team, and copy it when asked; the helper process of ``project_folder``.

Standard library only: ``project_folder`` runs this file by its path, in a process it can stop, because opening a
folder can block for as long as a computer waits for somebody to answer its question about it.

Nothing is ever written in the folder, and nothing its own git settings name is run: git reads the history through a
repository of our own, in a temporary folder, which borrows only the objects. The folder's hooks, filters, file
monitor, aliases, includes and saved addresses therefore never apply.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import unicodedata

MAX_FILES, MAX_BYTES, MAX_FILE_BYTES = 20_000, 500_000_000, 100_000_000
#: At most this many names in an accepted answer's lists, and in a refusal.
LISTED, REFUSED_NAMES = 50, 3
#: Left behind from a folder without git, whatever its `.gitignore` says. `dist` and `build` can be real work there.
CACHES = ("node_modules", ".venv", "__pycache__", ".pytest_cache", ".DS_Store")
#: Folders that hold keys, whatever is in them.
_KEY_FOLDERS = (".ssh", ".gnupg", ".kube", ".env")
#: How a file that surely holds keys is named, and one that may. Compared in lower case, without spaces around.
_KEYS = re.compile(r"(?!.*\.(pub|go|py|js|ts|rb|rs|java|c|h|cpp|cs|php|swift|kt|sh|md|html)$)"
                   r"id_(rsa|dsa|ecdsa|ed25519)([^a-z].*)?"
                   r"|credentials(\.json)?|\.netrc|_netrc|\.pgpass|\.pypirc|\.git-credentials|\.htpasswd|\.dev\.vars"
                   r"|service[-_]?account(?!s).*\.json|.*firebase-adminsdk.*\.json|client_secret.*\.json|authkey_.*\.p8"
                   r"|.+\.(p12|pfx|jks|keystore|ppk)", re.DOTALL)
_MAYBE = re.compile(r"service[-_]?account.*\.json|.+\.(pem|key|p8|tfvars|tfstate|tfstate\.backup)|\.npmrc"
                    r"|secrets?\.(json|ya?ml|toml|ini|env)", re.DOTALL)
_ENV = re.compile(r"\.env([^a-z].*)?|.+\.env", re.DOTALL)
#: A file in a folder called `credentials` that could be one, not source code.
_DATA = re.compile(r".+\.(json|ya?ml|txt|ini|toml)", re.DOTALL)
#: Last words in an `.env` file's name that say it only shows what belongs in one.
_SHOWS = {"example", "sample", "template", "dist", "defaults", "test", "schema"}
_BUSY = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply")
_CORE = {"autocrlf": ("true", "false", "input"), "eol": ("lf", "crlf", "native"), "filemode": ("true", "false"),
         "ignorecase": ("true", "false"), "precomposeunicode": ("true", "false"), "symlinks": ("true", "false")}
_DATALESS = 0x40000000  # macOS SF_DATALESS: the file is in a cloud folder and not on this computer


class Refused(Exception):
    """Why a folder can't be given. ``names`` are inside the folder, relative to it."""

    def __init__(self, reason: str, names=(), **facts):
        super().__init__(reason)
        names = list(names)
        self.answer = {"reason": reason, "names": [shown(name) for name in names[:REFUSED_NAMES]],
                       "count": len(names), **facts}


def shown(name: str) -> str:
    """A file's name as text that can't move a reader's cursor or pass for something else."""
    name = os.fsencode(name).decode("utf-8", "replace")
    return "".join(char if char.isprintable() else "\ufffd" for char in name)[:200]


def folded(name: str) -> str:
    """One spelling for names a Mac takes for the same file."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def within(path: str, folder: str) -> bool:
    path, folder = folded(path), folded(folder).rstrip("/")
    return path == folder or path.startswith(folder + "/")


def place(path: str, home: str, private) -> str | None:
    """Why no folder at *path* is ever given, from the path alone: nothing is read, so nothing is told."""
    if folded(path) == folded(home):
        return "home"
    if not within(path, home):
        return "outside_home"
    parts = folded(path)[len(folded(home).rstrip("/")) + 1:].split("/")
    if (parts[0] == "library" or any(part.startswith(".") for part in parts)
            or any(within(path, folder) or within(folder, path) for folder in private)):
        return "settings"
    return None


def key_kind(path: str) -> str | None:
    """Whether the names on *path* say that it holds keys: "key", "maybe" or None."""
    parts = [part.strip() for part in path.lower().rstrip("/").split("/")]
    last = parts[-1]
    if any(part in _KEY_FOLDERS for part in parts):
        return "key"
    if _ENV.fullmatch(last):
        words = [word for word in re.split(r"[^a-z]+", last) if word not in ("", "env", "copy")]
        return "maybe" if words and words[-1] in _SHOWS else "key"
    if _KEYS.fullmatch(last):
        return "key"
    if ".aws" in parts:
        inside = parts[parts.index(".aws") + 1:]
        signs_in = not inside or inside[0] in ("sso", "cli", "config") or last.startswith("credentials")
        return "key" if signs_in else "maybe"
    if _MAYBE.fullmatch(last) or last.startswith(".env") or "credentials" in parts[:-1] and _DATA.fullmatch(last):
        return "maybe"
    return None


def key_part(path: str) -> str:
    """The folder of keys that *path* is in, or *path* itself."""
    parts = path.split("/")
    for end, part in enumerate(parts, 1):
        if part.strip().lower() in _KEY_FOLDERS:
            return "/".join(parts[:end])
    return path


def open_reason(error: OSError) -> str:
    """macOS answers EPERM for a folder its privacy settings guard; a file mode answers EACCES."""
    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
        return "not_found"
    return "blocked" if error.errno == errno.EPERM else "unreadable"


def _program() -> tuple[str, str]:
    """git by its full path, and a PATH without the entries that mean "the folder you are in"."""
    path = os.pathsep.join(entry for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
                           if os.path.isabs(entry))
    program = shutil.which("git", path=path)
    # Without its developer tools a Mac has a stand-in there, which opens a window and waits for an answer.
    if program == "/usr/bin/git" and sys.platform == "darwin" and subprocess.run(
            ["/usr/bin/xcode-select", "-p"], stdin=subprocess.DEVNULL, capture_output=True).returncode:
        program = None
    if program is None:
        raise Refused("no_git")
    return program, path


class Git:
    """git on our own repository in *scratch*, looking at the files of *root*."""

    def __init__(self, scratch: str, root: str):
        self.dir, self.root = os.path.join(scratch, "look", ".git"), root
        self.program, path = _program()
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        # A home of its own: the person's own ignore list and attributes don't decide what a team gets.
        self.plain = {**env, "PATH": path, "HOME": scratch, "XDG_CONFIG_HOME": scratch, "GIT_CONFIG_GLOBAL": os.devnull,
                      "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                      "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "", "LC_ALL": "C"}
        self.env = {**self.plain, "GIT_DIR": self.dir, "GIT_WORK_TREE": root}

    def start(self, object_format: str = "sha1", core=()) -> None:
        os.mkdir(os.path.dirname(self.dir), 0o700)
        self._done(["init", "-q", "--template=", f"--object-format={object_format}", os.path.dirname(self.dir)],
                   self.plain, "/")
        os.makedirs(os.path.join(self.dir, "info"), exist_ok=True)
        # Both files repeat what the history says, and git believes them: one that is wrong would hide a commit.
        settings = [("commitGraph", "false"), ("multiPackIndex", "false"), *core]
        with open(f"{self.dir}/config", "a", encoding="utf-8") as config:
            config.write("[core]\n" + "".join(f"\t{key} = {value}\n" for key, value in settings))

    def _done(self, args, env, cwd, given: bytes | None = None) -> bytes:
        done = subprocess.run([self.program, *args], env=env, cwd=cwd, input=given or b"", capture_output=True)
        self._heard(done.stderr, done.returncode)
        return done.stdout

    @staticmethod
    def _heard(complaints: bytes, failed) -> None:
        """git goes on without what it couldn't read, and says so only here."""
        # A folder that git may not open has been seen already: `_walk` names it, or refuses.
        ends = {line.rpartition(b": ")[2].strip() for line in complaints.splitlines()
                if failed or not line.startswith(b"warning: could not open directory")}
        if b"Operation not permitted" in ends:
            raise Refused("blocked")
        if b"Permission denied" in ends:
            raise Refused("unreadable")
        if failed:
            raise Refused("git_unreadable")

    def run(self, *args, given: bytes | None = None, **env) -> bytes:
        return self._done(args, {**self.env, **env}, self.root, given)

    def settings(self, path: str, home: str | None = None) -> dict[str, str]:
        """What a git settings file says, read as text. Only for the person's own file, with their *home*, are its
        includes followed; never for a folder's."""
        env = {**self.plain, "HOME": home} if home else self.plain
        includes = "--includes" if home else "--no-includes"
        rows = self._done(["config", "--file", path, includes, "-z", "--list"], env, "/")
        pairs = (row.partition("\n") for row in os.fsdecode(rows).split("\0") if row)
        return {key.lower(): value.lower() if equals else "true" for key, equals, value in pairs}

    def names(self, *args, feed=(), index: str | None = None):
        """The NUL-separated answers of one git command, as they come."""
        env = {**self.env, "GIT_INDEX_FILE": index} if index else self.env
        # Files, not pipes, on the sides nobody reads while the answer streams: neither end can wait for the other.
        with open(self.dir + ".errors", "w+b") as errors, open(self.dir + ".feed", "w+b") as given:
            given.write(b"".join(os.fsencode(name) + b"\0" for name in feed))
            given.seek(0)
            child = subprocess.Popen([self.program, *args], env=env, cwd=self.root, stdin=given,
                                     stdout=subprocess.PIPE, stderr=errors)
            rest = b""
            try:
                while block := child.stdout.read(65536):
                    *whole, rest = (rest + block).split(b"\0")
                    yield from map(os.fsdecode, whole)
                failed = child.wait() or rest.strip()
                errors.seek(0)
                self._heard(errors.read(1_000_000), failed)
            finally:
                child.stdout.close()
                child.kill()
                child.wait()


def _real_folders(root: str, name: str, known: set) -> bool:
    """Whether every folder on the way to *name* is a real one, so that reading it stays inside *root*."""
    parts = name.split("/")[:-1]
    for end in range(1, len(parts) + 1):
        folder = "/".join(parts[:end])
        if folder not in known:
            try:
                if not stat.S_ISDIR(os.lstat(f"{root}/{folder}").st_mode):
                    return False
            except (FileNotFoundError, NotADirectoryError):
                return False
            known.add(folder)
    return True


def _away(info) -> bool:
    return bool(getattr(info, "st_flags", 0) & _DATALESS)


def _regular(root: str, name: str, limit: int = 1_000_000) -> bytes | None:
    """A small plain file's bytes; None when there is none. A link anywhere on the way, a pipe or a huge file refuses."""
    path, parts = root, name.split("/")
    for part in parts:  # one step at a time: a link on the way must not even be asked what it leads to
        path = f"{path}/{part}"
        try:
            info = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(info.st_mode):
            raise Refused("git_unsupported")
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise Refused("git_unsupported")
    if _away(info):
        raise Refused("not_here", [".git"])
    with open(path, "rb") as file:
        return file.read(limit + 1)


def _tip(git_dir: str) -> tuple[str, str]:
    """The branch that is checked out and its commit, read from the files so that no setting of the folder applies."""
    head = (_regular(git_dir, "HEAD") or b"").decode("utf-8", "replace").strip()
    if not head.startswith("ref: refs/heads/"):
        raise Refused("no_branch")
    ref = head[len("ref: "):]
    if ".." in ref or not ref.isprintable():
        raise Refused("git_unsupported")
    commit = (_regular(git_dir, ref) or b"").decode("ascii", "replace").strip()
    if not commit:
        for line in (_regular(git_dir, "packed-refs", 50_000_000) or b"").decode("utf-8", "replace").splitlines():
            if line.endswith(" " + ref):
                commit = line.split(" ")[0]
    if not commit:
        raise Refused("nothing_saved")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise Refused("git_unsupported")
    return ref[len("refs/heads/"):], commit


def _objects(git_dir: str) -> int:
    """The history's bytes. Refuses a history that is partly somewhere else: git would follow it there."""
    def stop(error):
        raise error

    folder, total = f"{git_dir}/objects", 0
    if not os.path.lexists(folder) or not stat.S_ISDIR(os.lstat(folder).st_mode):
        raise Refused("git_unsupported")
    for above, folders, files in os.walk(folder, onerror=stop):
        for name in folders + files:
            info = os.lstat(f"{above}/{name}")
            if not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
                raise Refused("git_unsupported")
            if _away(info):
                raise Refused("not_here", [".git"])
            total += info.st_size if stat.S_ISREG(info.st_mode) else 0
    return total


def _borrow(git: Git, git_dir: str, home: str) -> int:
    """Set up our repository on this folder's objects and answer their bytes. Refuses what it can't stand in for."""
    size = _objects(git_dir)
    if any(map(os.path.lexists, (f"{git_dir}/commondir", f"{git_dir}/objects/info/alternates"))):
        raise Refused("git_unsupported")
    if _regular(git_dir, "config") is None:
        raise Refused("git_unsupported")
    values = git.settings(f"{git_dir}/config")
    on = ("true", "yes", "on", "1")
    if values.get("extensions.worktreeconfig") in on and _regular(git_dir, "config.worktree") is not None:
        values.update(git.settings(f"{git_dir}/config.worktree"))
    if (os.path.lexists(f"{git_dir}/shallow") or "extensions.partialclone" in values
            or values.get("core.sparsecheckout") in on
            or any(key.startswith("remote.") and key.endswith(".promisor") for key in values)):
        raise Refused("partial")
    object_format = values.get("extensions.objectformat", "sha1")
    if ("core.worktree" in values or values.get("extensions.refstorage", "files") != "files"
            or object_format not in ("sha1", "sha256")):
        raise Refused("git_unsupported")
    # How the person's own git reads line endings decides whether a file counts as changed. Only these two words.
    for path in (f"{home}/.gitconfig", f"{home}/.config/git/config"):
        if os.path.isfile(path):
            try:
                own = git.settings(path, home)
            except Refused:
                continue
            for key in ("core.autocrlf", "core.eol"):
                if key in own:
                    values.setdefault(key, own[key])
    git.start(object_format, [(key, values["core." + key]) for key, allowed in _CORE.items()
                              if values.get("core." + key) in allowed])
    with open(f"{git.dir}/objects/info/alternates", "wb") as file:
        file.write(os.fsencode(f"{git_dir}/objects") + b"\n")
    for name in ("info/exclude", "info/attributes"):
        if (text := _regular(git_dir, name)) is not None:
            with open(f"{git.dir}/{name}", "wb") as file:
                file.write(text)
    return size


def _same_names(names) -> None:
    """Two names a Mac takes for one file would silently become one."""
    seen: dict[str, str] = {}
    for name in names:
        parts = name.split("/")
        for end in range(1, len(parts) + 1):
            part = "/".join(parts[:end])
            if seen.setdefault(folded(part), part) != part:
                raise Refused("same_name", [seen[folded(part)], part])


def _measure(root: str, names) -> int:
    """The files' bytes. Refuses one that is too large or that isn't on this computer."""
    total, away, large = 0, [], []
    for name in names:
        info = os.lstat(f"{root}/{name}")
        if _away(info):
            away.append(name)
        elif info.st_size > MAX_FILE_BYTES:
            large.append(name)
        total += info.st_size
    if away or large:
        raise Refused("not_here" if away else "large_file", away or large)
    return total


def _links(root: str, names) -> list[str]:
    """The links that would lead nowhere in a copy of *names*. Refuses one that leads outside.

    Worked out from the links' own text, so that following one never reads anything outside the folder.
    """
    links = {folded(name): os.readlink(f"{root}/{name}") for name in names if os.path.islink(f"{root}/{name}")}
    files, folders = {folded(name) for name in names}, {""}
    for name in files:
        parts = name.split("/")
        folders.update("/".join(parts[:end]) for end in range(1, len(parts)))
    outside, nowhere = [], []
    for name in names:
        if folded(name) not in links:
            continue
        at, left, hops, lost = [], folded(name).split("/"), 0, False
        while left and hops <= 40:
            part = left.pop(0)
            if part == "..":
                if not at:
                    break
                lost = lost or "/".join(at) not in folders  # nothing leads back from what isn't there
                at.pop()
            elif part not in ("", "."):
                at.append(part)
                if (target := links.get("/".join(at))) is not None:
                    hops += 1
                    if target.startswith("/"):
                        break
                    at.pop()
                    left = folded(target).split("/") + left
        else:
            if at[:1] != [".git"]:
                if lost or hops > 40 or "/".join(at) not in files | folders:
                    nowhere.append(name)
                continue
        outside.append(name)
    if outside:
        raise Refused("link_outside", outside)
    return nowhere


def _counted(names) -> list[str]:
    kept = []
    for name in names:
        kept.append(name)
        if len(kept) > MAX_FILES:
            raise Refused("too_many")
    return kept


def _split(names) -> tuple[list[str], set[str], list[str]]:
    """*names* without the key files, the key files or folders, and the names that may hold a key."""
    kept, keys, maybe = [], set(), []
    for name in names:
        kind = key_kind(name)
        if kind == "key":
            keys.add(key_part(name))
        else:
            kept.append(name)
            if kind:
                maybe.append(name)
    return kept, keys, maybe


def _saved(git: Git, root: str, commit: str) -> dict[str, str]:
    """The files of *commit*, each with its mode and content id, all of them there as plain files inside *root*."""
    saved = {}
    for row in _counted(git.names("ls-tree", "-r", "-z", "--full-tree", commit)):
        facts, name = row.split("\t", 1)
        mode, _, content = facts.split(" ")
        saved[name] = f"{mode} {content}"
    # git's records can name any place at all: nothing is looked up until every name is known to stay inside.
    if any(part in ("", ".", "..") or folded(part) == ".git" for name in saved for part in name.split("/")):
        raise Refused("git_unsupported")
    if inner := [name for name, facts in saved.items() if facts.startswith("160000")]:
        raise Refused("inner_git", inner)
    _same_names(saved)
    changed, known = [], set()
    for name in saved:
        if not _real_folders(root, name, known) or not os.path.lexists(f"{root}/{name}"):
            changed.append(name)
        elif not stat.S_ISREG(mode := os.lstat(f"{root}/{name}").st_mode) and not stat.S_ISLNK(mode):
            changed.append(name)
    if changed:
        raise Refused("changed", changed)
    return saved


def _staged(git: Git, git_dir: str, saved: dict[str, str]) -> None:
    """What was added but not saved is only in the folder's own index, so that one is read too, from a copy."""
    index = _regular(git_dir, "index", 100_000_000)
    if index is None:
        return
    for name in ["index", *(name for name in os.listdir(git_dir) if name.startswith("sharedindex."))]:
        with open(f"{git.dir}/{'theirs' if name == 'index' else name}", "wb") as file:
            file.write(index if name == "index" else _regular(git_dir, name, 100_000_000) or b"")
    staged = {}
    for row in git.names("ls-files", "-s", "-z", index=f"{git.dir}/theirs"):
        facts, name = row.split("\t", 1)
        staged[name] = facts.rpartition(" ")[0]
    if changed := sorted(name for name in {*saved, *staged} if saved.get(name) != staged.get(name)):
        raise Refused("changed", changed)


def _walk(root: str, skip=()) -> dict[str, str]:
    """Everything in *root* that is no folder with something in it, and what it is. Before git reads anything there."""
    found, waiting = {}, [""]
    while waiting:
        folder = waiting.pop()
        try:
            entries = list(os.scandir(f"{root}/{folder}"))
        except PermissionError as error:
            found[folder] = open_reason(error)
            continue
        if folder and not entries:
            found[folder] = "empty"
        for entry in entries:
            name = folder + entry.name
            if folded(entry.name) == ".git":
                if folder:
                    found[name] = "inner"
            elif entry.is_dir(follow_symlinks=False):
                if entry.name not in skip:
                    waiting.append(f"{name}/")
            elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                found[name] = "skipped"
                if entry.name in (".gitignore", ".gitattributes") and _away(entry.stat(follow_symlinks=False)):
                    raise Refused("not_here", [name])
            else:
                found[name] = "special"
                if entry.name in (".gitignore", ".gitattributes"):
                    raise Refused("git_unsupported")  # git would wait for it
    return found


def _untold(there: dict[str, str], told, refused=("blocked", "unreadable")) -> dict[str, str]:
    """What is *there* and that git said nothing about: empty folders, pipes, what is left of another git project."""
    told = {folded(name.rstrip("/")) for name in told}
    left = {}
    for name, why in there.items():
        parts = folded(name.rstrip("/")).split("/")
        if not any("/".join(parts[:end]) in told for end in range(1, len(parts) + 1)):
            if why in refused:
                raise Refused(why)
            left[name] = why
    return left


def _git_folder(git: Git, root: str, home: str, history: bool) -> dict:
    git_dir = f"{root}/.git"
    if not stat.S_ISDIR(os.lstat(git_dir).st_mode):
        raise Refused("git_unsupported")
    if any(os.path.lexists(f"{git_dir}/{name}") for name in _BUSY):
        raise Refused("busy")
    past = _borrow(git, git_dir, home)
    there = _walk(root)
    branch, commit = _tip(git_dir)
    with open(f"{git.dir}/HEAD", "w", encoding="ascii") as file:
        file.write(commit + "\n")
    saved = _saved(git, root, commit)
    size = _measure(root, saved)
    answers = git.names("check-attr", "--stdin", "-z", "filter", feed=saved)
    if any(value not in ("unspecified", "unset") for _, _, value in zip(answers, answers, answers)):
        raise Refused("filter")
    _staged(git, git_dir, saved)
    git.run("read-tree", commit)
    changed, behind = [], []
    for row in git.names("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal",
                         "--ignored=traditional", "--ignore-submodules=all"):
        mark, name = row[:2], row[3:]
        if mark not in ("??", "!!"):
            changed.append(name)
        else:
            behind.append((name, "key" if key_kind(name) == "key" else "ignored" if mark == "!!" else "not_in_git"))
    if changed:
        raise Refused("changed", changed)

    behind.extend(_untold(there, [*saved, *(name for name, _ in behind)], refused=("blocked",)).items())
    kept, keys, maybe = _split(saved)
    if history:
        earlier = {name.lstrip("\n") for name in git.names(
            "log", "-c", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "--format=", "-z", commit)}
        _, old_keys, old_maybe = _split(earlier)
        if keys | old_keys:
            raise Refused("key_in_git", sorted(keys | old_keys))
        maybe, size = [*maybe, *old_maybe], size + past
    return {"kind": "git", "branch": shown(branch), "commit": commit, "history": history, "files": len(kept),
            "bytes": size, "behind": behind + [(name, "key") for name in keys], "maybe": set(maybe),
            "nowhere": _links(root, kept), "kept": kept}


def _plain_folder(git: Git, root: str) -> dict:
    if all(os.path.lexists(f"{root}/{name}") for name in ("HEAD", "objects", "refs")):
        raise Refused("git_unsupported")
    git.start()
    there = _walk(root, CACHES)
    # Excluded on the command line, which no `!node_modules` of the folder's own `.gitignore` can take back.
    skip = [f"--exclude={name}" for name in CACHES]
    kept, keys, maybe = _split(_counted(git.names("ls-files", "-z", "--others", "--exclude-standard", *skip)))
    if inner := [name.rstrip("/") for name in kept if name.endswith("/")]:  # git doesn't look into another project
        raise Refused("inner_git", inner)
    behind = {name: "key" for name in keys}
    for name in git.names("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", *skip):
        base = name.rstrip("/").split("/")[-1]
        behind.setdefault(name, "key" if key_kind(name) == "key" else "cache" if base in CACHES else "ignored")
    left = _untold(there, (*kept, *behind))
    if inner := [name.rpartition("/")[0] for name, why in left.items() if why == "inner"]:
        raise Refused("inner_git", inner)
    behind.update(left)
    if not kept:
        raise Refused("empty")
    _same_names(kept)
    return {"kind": "folder", "files": len(kept), "bytes": _measure(root, kept), "behind": list(behind.items()),
            "maybe": set(maybe), "nowhere": _links(root, kept), "kept": kept}


def _seen(root: str, kept) -> str:
    """The files' names, sizes, modes and times in one word: the same word means that nobody touched them."""
    said = hashlib.sha256()
    for name in sorted(kept):
        info = os.lstat(f"{root}/{name}")
        said.update(os.fsencode(name) + f"\0{info.st_size} {info.st_mode} {info.st_mtime_ns}\0".encode())
    return said.hexdigest()


def _commit_of_files(git: Git, root: str, kept, title: str) -> str:
    """One commit of a folder without git: each file's own bytes, whatever its `.gitattributes` asks for."""
    rows, plain = [], []
    for name in kept:
        info = os.lstat(f"{root}/{name}")
        if stat.S_ISLNK(info.st_mode):
            content = git.run("hash-object", "-w", "--stdin", given=os.fsencode(os.readlink(f"{root}/{name}")))
            rows.append(("120000", content.decode().strip(), name))
        elif "\n" in name:  # the list below holds one name on a line
            with open(f"{root}/{name}", "rb") as file:
                rows.append((_mode(info), git.run("hash-object", "-w", "--stdin", given=file.read()).decode().strip(), name))
        else:
            plain.append((_mode(info), name))
    listed = b"".join(os.fsencode(f"{root}/{name}") + b"\n" for _, name in plain)
    contents = git.run("hash-object", "-w", "--no-filters", "--stdin-paths", given=listed).decode().split()
    rows += [(mode, content, name) for (mode, name), content in zip(plain, contents, strict=True)]
    return _commit_of_rows(git, rows, title)


_BY = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
       for what, value in (("NAME", "Claudlobby"), ("EMAIL", "claudlobby@project.invalid"))}


def _mode(info) -> str:
    return "100755" if info.st_mode & stat.S_IXUSR else "100644"


def _commit_of_rows(git: Git, rows, title: str) -> str:
    index = f"{git.dir}/given"
    git.run("update-index", "-z", "--index-info", GIT_INDEX_FILE=index, given=b"".join(
        f"{mode} {content}\t".encode() + os.fsencode(name) + b"\0" for mode, content, name in rows))
    tree = git.run("write-tree", GIT_INDEX_FILE=index).decode().strip()
    return git.run("commit-tree", tree, "-m", title, **_BY).decode().strip()


def _copy(git: Git, root: str, found: dict, into: str, title: str) -> str:
    """Put what was found in the new bare repository *into*, and answer its commit. It gets no ref here."""
    if found["kind"] == "folder":
        commit = _commit_of_files(git, root, found["kept"], title)
    elif found["history"]:
        commit = found["commit"]
    else:
        kept = set(found["kept"])
        rows = [(*facts.split(" ")[::2], name) for facts, name in
                (row.split("\t", 1) for row in git.names("ls-tree", "-r", "-z", "--full-tree", found["commit"])) if name in kept]
        commit = _commit_of_rows(git, rows, title)
    object_format = "sha256" if len(commit) == 64 else "sha1"
    git._done(["init", "-q", "--bare", "--template=", "--initial-branch=main", f"--object-format={object_format}", into],
              git.plain, "/")
    pack = f"{git.dir}/given.pack"
    with open(pack, "wb") as file:
        done = subprocess.run([git.program, "pack-objects", "--revs", "--stdout", "-q"], env=git.env, cwd="/",
                              input=commit.encode() + b"\n", stdout=file, stderr=subprocess.DEVNULL)
    if done.returncode:
        raise Refused("git_unreadable")
    env = {**git.plain, "GIT_DIR": into}
    with open(pack, "rb") as file:
        done = subprocess.run([git.program, "index-pack", "--stdin"], env=env, cwd="/", stdin=file,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if done.returncode:
        raise Refused("git_unreadable")
    git._done(["rev-list", "--objects", "--quiet", commit], env, "/")  # everything it needs came along
    return commit


def scan(asked: dict, opened) -> dict:
    """Look at ``asked["path"]``; *opened* is called once the computer let us in."""
    home, root = asked["home"], os.path.realpath(asked["path"])
    if any(ord(char) < 32 for char in root):
        raise Refused("git_unsupported")  # git's own files hold one path on a line
    if place(root, home, asked["private"]):  # asked once more, now that links are followed
        raise Refused("leads_away")
    try:
        os.listdir(root)
    except OSError as error:
        raise Refused(open_reason(error)) from None
    opened()
    for team, folder in asked["taken"]:
        folder = os.path.realpath(folder)
        if within(root, folder) or within(folder, root):
            raise Refused("taken", team=shown(team))
    git = Git(asked["scratch"], root)
    if os.path.lexists(f"{root}/.git"):
        found = _git_folder(git, root, home, asked["history"])
    else:
        above = os.path.dirname(root)
        while folded(above) != folded(home):
            if os.path.lexists(f"{above}/.git"):
                # Its name only when the person gave it themself, not when a link led here.
                raise Refused("inside_git", [os.path.basename(above)] if within(asked["path"], above) else [])
            above = os.path.dirname(above)
        found = _plain_folder(git, root)
    if found["bytes"] > MAX_BYTES:
        raise Refused("too_large")
    behind = sorted(found.pop("behind"), key=lambda row: (row[1] != "key", row))
    maybe, nowhere = sorted(found.pop("maybe")), found.pop("nowhere")
    # What a yes was given to: the same files, with the same list of what stays behind.
    seen = _seen(root, found["kept"]) if found["kind"] == "folder" else found["commit"]
    whole = json.dumps([root, seen, found.get("branch"), found.get("history"), behind, maybe, nowhere])
    found["fingerprint"] = hashlib.sha256(whole.encode()).hexdigest()
    if asked.get("into"):
        if asked["expect"] != found["fingerprint"]:
            raise Refused("not_the_same")
        found["copied"] = _copy(git, root, found, asked["into"], asked["title"])
        if found["kind"] == "folder" and _seen(root, found["kept"]) != seen:
            raise Refused("moving")
    del found["kept"]
    return {**found, "stays_behind": [{"name": shown(name), "why": why} for name, why in behind[:LISTED]],
            "stays_behind_count": len(behind), "maybe_keys": [shown(name) for name in maybe[:LISTED]],
            "maybe_keys_count": len(maybe), "broken_links": [shown(name) for name in nowhere[:LISTED]],
            "broken_links_count": len(nowhere)}


def main() -> None:
    def say(answer: dict) -> None:
        print(json.dumps(answer), flush=True)

    try:
        asked = json.load(sys.stdin)
        # Whoever asked may be gone, and git with nobody to stop it. This process leads a group of its own.
        signal.signal(signal.SIGALRM, lambda *_: os.killpg(0, signal.SIGKILL))
        signal.alarm(asked["seconds"])
        say({"found": scan(asked, lambda: say({"opened": True}))})
    except Refused as refused:
        say({"refused": refused.answer})
    except OSError as error:
        # A file that went away while we read is a folder somebody is working in.
        gone = error.errno in (errno.ENOENT, errno.ENOTDIR)
        say({"refused": {"reason": "moving" if gone else open_reason(error), "names": [], "count": 0}})


if __name__ == "__main__":
    main()
