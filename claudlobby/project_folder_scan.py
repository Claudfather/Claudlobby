"""Read one folder a person wants to give a team; the helper process of ``project_folder``.

Standard library only: ``project_folder`` runs this file by its path, in a process it can stop, because opening a
folder can block for as long as a computer waits for somebody to answer its question about it.

Nothing is ever written in the folder, and nothing its own git settings name is run: git reads the history through a
repository of our own, in a temporary folder, which borrows only the objects. The folder's hooks, filters, file
monitor, aliases, includes and saved addresses therefore never apply.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import subprocess
import sys
import unicodedata

MAX_FILES, MAX_BYTES, MAX_FILE_BYTES = 20_000, 500_000_000, 100_000_000
#: At most this many names in an accepted answer's lists, and in a refusal.
LISTED, REFUSED_NAMES = 50, 3
#: Left behind from a folder without git, whatever its `.gitignore` says. `dist` and `build` can be real work there.
CACHES = ("node_modules", ".venv", "__pycache__", ".pytest_cache", ".DS_Store")
#: How a file or folder that surely holds keys is named, and one that may. Compared in lower case.
_KEYS = re.compile(r"\.env|\.env\.(?!example$|sample$|template$|dist$|test$|defaults$).+|.+\.env|id_(rsa|dsa|ecdsa|ed25519)"
                   r"|credentials(\.json)?|\.netrc|_netrc|\.pgpass|\.pypirc|\.git-credentials|\.htpasswd"
                   r"|service[-_]account.*\.json|client_secret.*\.json|.+\.(p12|pfx|jks|keystore|ppk)"
                   r"|\.ssh|\.gnupg|\.aws|\.kube")
_MAYBE = re.compile(r"\.env\..+|\.envrc|\.npmrc|.+\.(pem|key|tfvars|tfstate)|secrets?\.(json|ya?ml|toml|ini|env)")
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
    if within(home, path):
        return "home"
    if not within(path, home):
        return "outside_home"
    parts = folded(path)[len(folded(home).rstrip("/")) + 1:].split("/")
    if parts[0] == "library" or any(part.startswith(".") for part in parts):
        return "settings"
    if any(within(path, folder) or within(folder, path) for folder in private):
        return "settings"
    return None


def key_kind(path: str) -> str | None:
    """Whether a name on *path* says that it holds keys: "key", "maybe" or None."""
    parts = path.lower().rstrip("/").split("/")
    if any(_KEYS.fullmatch(part) for part in parts):
        return "key"
    return "maybe" if _MAYBE.fullmatch(parts[-1]) else None


def key_part(path: str) -> str:
    """The shortest part of *path* that is a key file or folder."""
    parts = path.split("/")
    for end in range(1, len(parts) + 1):
        if key_kind("/".join(parts[:end])) == "key":
            return "/".join(parts[:end])
    return path


def open_reason(error: OSError) -> str:
    """macOS answers EPERM for a folder its privacy settings guard; a file mode answers EACCES."""
    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
        return "not_found"
    return "blocked" if error.errno == errno.EPERM else "unreadable"


class Git:
    """git on our own repository in *scratch*, looking at the files of *root*."""

    def __init__(self, scratch: str, root: str):
        self.dir, self.root = os.path.join(scratch, "look", ".git"), root
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.plain = {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1",
                      "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
                      "GIT_ALLOW_PROTOCOL": "", "LC_ALL": "C"}
        self.env = {**self.plain, "GIT_DIR": self.dir, "GIT_WORK_TREE": root}

    def start(self, object_format: str = "sha1") -> None:
        os.mkdir(os.path.dirname(self.dir), 0o700)
        self._done(["init", "-q", "--template=", f"--object-format={object_format}", os.path.dirname(self.dir)],
                   self.plain, os.path.dirname(self.dir))
        os.makedirs(os.path.join(self.dir, "info"), exist_ok=True)

    def _done(self, args, env, cwd) -> bytes:
        try:
            done = subprocess.run(["git", *args], env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True)
        except OSError:
            raise Refused("no_git") from None
        if done.returncode:
            raise Refused("git_unreadable")
        return done.stdout

    def run(self, *args) -> bytes:
        return self._done(args, self.env, self.root)

    def settings(self, path: str) -> list[tuple[str, str]]:
        """What a git settings file says, read as text: its includes are not followed."""
        rows = self._done(["config", "--file", path, "--no-includes", "-z", "--list"], self.plain, "/")
        pairs = (row.partition("\n") for row in os.fsdecode(rows).split("\0") if row)
        return [(key.lower(), value) for key, _, value in pairs]

    def names(self, *args, feed=None, index: str | None = None):
        """The NUL-separated answers of one git command, as they come. A complaint of git's means that it left
        something out, so it refuses."""
        env = {**self.env, "GIT_INDEX_FILE": index} if index else self.env
        # Files, not pipes, on the sides nobody reads while the answer streams: neither end can wait for the other.
        with open(self.dir + ".errors", "w+b") as errors, open(self.dir + ".feed", "w+b") as given:
            given.write(b"".join(os.fsencode(name) + b"\0" for name in feed or ()))
            given.seek(0)
            try:
                child = subprocess.Popen(["git", *args], env=env, cwd=self.root, stdin=given,
                                         stdout=subprocess.PIPE, stderr=errors)
            except OSError:
                raise Refused("no_git") from None
            rest = b""
            try:
                while block := child.stdout.read(65536):
                    *whole, rest = (rest + block).split(b"\0")
                    yield from map(os.fsdecode, whole)
                if child.wait() or rest.strip():
                    raise Refused("git_unreadable")
                if errors.tell():
                    raise Refused("unreadable")
            finally:
                child.stdout.close()
                child.kill()
                child.wait()


def _regular(path: str, limit: int) -> bytes | None:
    """A small plain file's bytes; None when there is none. A link, a pipe or a huge file refuses."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise Refused("git_unsupported")
    with open(path, "rb") as file:
        return file.read(limit + 1)


def _tip(git_dir: str) -> tuple[str, str]:
    """The branch that is checked out and its commit, read from the files so that no setting of the folder applies."""
    head = (_regular(f"{git_dir}/HEAD", 4096) or b"").decode("utf-8", "replace").strip()
    if not head.startswith("ref: refs/heads/"):
        raise Refused("no_branch")
    ref = head[len("ref: "):]
    if ".." in ref or not ref.isprintable():
        raise Refused("git_unsupported")
    commit = (_regular(f"{git_dir}/{ref}", 4096) or b"").decode("ascii", "replace").strip()
    if not commit:
        for line in (_regular(f"{git_dir}/packed-refs", 50_000_000) or b"").decode("utf-8", "replace").splitlines():
            if line.endswith(" " + ref):
                commit = line.split(" ")[0]
    if not commit:
        raise Refused("nothing_saved")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise Refused("git_unsupported")
    return ref[len("refs/heads/"):], commit


def _borrow(git: Git, git_dir: str) -> None:
    """Our repository, on this folder's objects. Refuses what it can't stand in for."""
    objects = f"{git_dir}/objects"
    if not all(stat.S_ISDIR(os.lstat(path).st_mode) for path in (objects, f"{objects}/info") if os.path.lexists(path)):
        raise Refused("git_unsupported")
    if not os.path.isdir(objects) or any(map(os.path.lexists, (f"{git_dir}/commondir", f"{objects}/info/alternates"))):
        raise Refused("git_unsupported")
    if _regular(f"{git_dir}/config", 1_000_000) is None:
        raise Refused("git_unsupported")
    said = git.settings(f"{git_dir}/config")
    values = {key: value.lower() for key, value in said}
    if (os.path.lexists(f"{git_dir}/shallow") or "extensions.partialclone" in values
            or values.get("core.sparsecheckout") in ("true", "yes", "on", "1")
            or any(key.startswith("remote.") and key.endswith(".promisor") for key in values)):
        raise Refused("partial")
    if ("core.worktree" in values or values.get("extensions.refstorage", "files") != "files"
            or values.get("extensions.worktreeconfig") in ("true", "yes", "on", "1")):
        raise Refused("git_unsupported")
    object_format = values.get("extensions.objectformat", "sha1")
    if object_format not in ("sha1", "sha256"):
        raise Refused("git_unsupported")
    git.start(object_format)
    with open(f"{git.dir}/config", "a", encoding="utf-8") as config:
        config.write("[core]\n" + "".join(f"\t{key} = {values['core.' + key]}\n" for key, allowed in _CORE.items()
                                          if values.get("core." + key) in allowed))
    with open(f"{git.dir}/objects/info/alternates", "wb") as file:
        file.write(os.fsencode(objects) + b"\n")
    for name in ("exclude", "attributes"):
        if (text := _regular(f"{git_dir}/info/{name}", 1_000_000)) is not None:
            with open(f"{git.dir}/info/{name}", "wb") as file:
                file.write(text)


def _history_bytes(git_dir: str) -> int:
    total = 0
    for folder, _, files in os.walk(f"{git_dir}/objects"):
        total += sum(os.lstat(os.path.join(folder, name)).st_size for name in files)
    return total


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
    """The files' bytes. Refuses one that is too large, that isn't on this computer, or that links outside."""
    total, outside, away, large = 0, [], [], []
    for name in names:
        path = os.path.join(root, name)
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            parts = os.readlink(path).split("/")
            down = next((at for at, part in enumerate(parts) if part not in ("..", ".")), len(parts))
            # Only leading `..`: after a folder that is itself a link, `..` leads somewhere else.
            inside = parts[0] != "" and ".." not in parts[down:] and parts[:down].count("..") <= name.count("/")
            base = name.split("/")[:-1]
            target = base[:len(base) - parts[:down].count("..")] + parts[down:] if inside else []
            if not inside or target[:1] == [".git"]:
                outside.append(name)
        elif getattr(info, "st_flags", 0) & _DATALESS:
            away.append(name)
        elif info.st_size > MAX_FILE_BYTES:
            large.append(name)
        total += info.st_size
    for reason, found in (("link_outside", outside), ("not_here", away), ("large_file", large)):
        if found:
            raise Refused(reason, found)
    return total


def _counted(names) -> list[str]:
    kept = []
    for name in names:
        kept.append(name)
        if len(kept) > MAX_FILES:
            raise Refused("too_many")
    return kept


def _git_folder(git: Git, root: str, history: bool) -> dict:
    git_dir = f"{root}/.git"
    if not stat.S_ISDIR(os.lstat(git_dir).st_mode):
        raise Refused("git_unsupported")
    if any(os.path.lexists(f"{git_dir}/{name}") for name in _BUSY):
        raise Refused("busy")
    branch, commit = _tip(git_dir)
    _borrow(git, git_dir)
    with open(f"{git.dir}/HEAD", "w", encoding="ascii") as file:
        file.write(commit + "\n")
    rows = _counted(git.names("ls-tree", "-r", "-z", "--full-tree", commit))
    kinds = {name: row.split(" ")[0] for row, name in (entry.split("\t", 1) for entry in rows)}
    if inner := [name for name, mode in kinds.items() if mode == "160000"]:
        raise Refused("inner_git", inner)
    _same_names(kinds)
    absent = [name for name in kinds if not os.path.lexists(os.path.join(root, name))]
    if absent:
        raise Refused("changed", absent)
    size = _measure(root, kinds)
    answers = git.names("check-attr", "--stdin", "-z", "filter", feed=kinds)
    if filtered := [name for name, _, value in zip(answers, answers, answers) if value not in ("unspecified", "unset")]:
        raise Refused("filter", filtered)

    # What was added but not saved yet is only in the folder's own index, so that one is read too, from a copy.
    if (index := _regular(f"{git_dir}/index", 100_000_000)) is not None:
        for name in os.listdir(git_dir):
            if name.startswith("sharedindex."):
                with open(f"{git.dir}/{name}", "wb") as file:
                    file.write(_regular(f"{git_dir}/{name}", 100_000_000) or b"")
        with open(f"{git.dir}/theirs", "wb") as file:
            file.write(index)
        if added := [name for name in git.names("ls-files", "-z", index=f"{git.dir}/theirs") if name not in kinds]:
            raise Refused("changed", dict.fromkeys(added))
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

    keys = {key_part(name): "key" for name in kinds if key_kind(name) == "key"}
    maybe = {name for name in kinds if key_kind(name) == "maybe"}
    if history:
        for name in git.names("log", "-c", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv",
                              "--format=", "-z", commit):
            name = name.lstrip("\n")
            kind = key_kind(name) if name else None
            if kind == "key":
                keys[key_part(name)] = "key"
            elif kind:
                maybe.add(name)
        if keys:
            raise Refused("key_in_git", sorted(keys))
        size += _history_bytes(git_dir)
    kept = [name for name in kinds if key_kind(name) != "key"]
    return {"kind": "git", "branch": shown(branch), "commit": commit, "history": history, "files": len(kept),
            "bytes": size, "behind": behind + sorted(keys.items()), "maybe": sorted(maybe)}


def _plain_folder(git: Git, root: str) -> dict:
    if all(os.path.lexists(f"{root}/{name}") for name in ("HEAD", "objects", "refs")):
        raise Refused("git_unsupported")
    git.start()
    # Excluded on the command line, which no `!node_modules` of the folder's own `.gitignore` can take back.
    skip = [f"--exclude={name}" for name in CACHES]
    names = git.names("ls-files", "-z", "--others", "--exclude-standard", *skip)
    behind: dict[str, str] = {}
    kept, inner = [], []
    for name in names:
        if key_kind(name) == "key":
            behind[key_part(name)] = "key"
        elif name.endswith("/"):
            inner.append(name.rstrip("/"))
        else:
            kept.append(name)
            if len(kept) > MAX_FILES:
                raise Refused("too_many")
    if inner:
        raise Refused("inner_git", inner)
    for name in git.names("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", *skip):
        base = name.rstrip("/").split("/")[-1]
        behind.setdefault(name, "key" if key_kind(name) == "key" else "cache" if base in CACHES else "ignored")
    if not kept:
        raise Refused("empty")
    _same_names(kept)
    return {"kind": "folder", "files": len(kept), "bytes": _measure(root, kept), "behind": sorted(behind.items()),
            "maybe": sorted(name for name in kept if key_kind(name) == "maybe")}


def scan(asked: dict, opened) -> dict:
    """Look at ``asked["path"]``; *opened* is called once the computer let us in."""
    home, root = asked["home"], os.path.realpath(asked["path"])
    if reason := place(root, home, asked["private"]):
        raise Refused(reason)
    try:
        os.listdir(root)
    except OSError as error:
        raise Refused(open_reason(error)) from None
    opened()
    for team, folder in asked["taken"]:
        folder = os.path.realpath(folder)
        if within(root, folder) or within(folder, root):
            raise Refused("taken", team=shown(team))
    if os.path.lexists(f"{root}/.git"):
        found = _git_folder(Git(asked["scratch"], root), root, asked["history"])
    else:
        above = os.path.dirname(root)
        while within(above, home) and not within(home, above):
            if os.path.lexists(f"{above}/.git"):
                raise Refused("inside_git", [os.path.basename(above)])
            above = os.path.dirname(above)
        found = _plain_folder(Git(asked["scratch"], root), root)
    if found["bytes"] > MAX_BYTES:
        raise Refused("too_large")
    behind, maybe = found.pop("behind"), found.pop("maybe")
    return {**found, "stays_behind": [{"name": shown(name), "why": why} for name, why in
                                      sorted(behind, key=lambda row: (row[1] != "key", row))[:LISTED]],
            "stays_behind_count": len(behind), "maybe_keys": [shown(name) for name in maybe[:LISTED]],
            "maybe_keys_count": len(maybe)}


def main() -> None:
    def say(answer: dict) -> None:
        print(json.dumps(answer), flush=True)

    try:
        say({"found": scan(json.load(sys.stdin), lambda: say({"opened": True}))})
    except Refused as refused:
        say({"refused": refused.answer})
    except OSError as error:
        # A file that went away while we read is a folder somebody is working in.
        gone = error.errno in (errno.ENOENT, errno.ENOTDIR)
        say({"refused": {"reason": "moving" if gone else open_reason(error), "names": [], "count": 0}})


if __name__ == "__main__":
    main()
