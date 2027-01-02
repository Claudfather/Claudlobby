#!/bin/sh
# Fixed regular-user preparation/status. No root/provider/lifecycle actions.
# Caller supplies exactly one canonical ASCII JSON line (<=512 bytes), then EOF:
# expected_uid, schema_version=1, source_revision=reviewed lowercase 40-hex pin.
# A future authenticated transport hardcodes action/pin and validates the entire
# single <=8192-byte result plus exit status; the current browser door cannot
# carry this operation. Budgets: prepare 900s, status 15s including child drain.
# recorded_complete is retained preparation evidence, never fresh runtime or
# dependency readiness. Status alone reports recorded_in_use for that same
# verified preparation once this product's own setup has added to it (its
# updater's job definition included); it reads none of that later state, and
# prepare still refuses it rather than adopt or replace anything. After unknown
# dispatch, inspect only; absent is an observation and cannot authorize an
# automatic retry or prove remote shutdown.
# The update actions (update-status, update, update-continue) read and move an
# installation this script prepared: one canonical line naming expected_uid and
# the action's own keys; their answers carry the action's own names.
# update-status asked with ingress_node_key also reads, writing nothing, whether
# Tailscale Serve already holds exactly the route the root ingress card would set;
# with system_leaf_sha256 too, whether the root system card left its settled note
# for that leaf (settled), for an earlier leaf this script's ledger lists as enough
# for this revision (optional), or neither (unsettled). Asked with detail_version 1 it
# also names what it otherwise answers as unavailable, and any of the three asked with closed_version 1
# names an update that closed itself; update-status asked with bots_version 1 also says which bots the
# start or update on record has brought up: see the owner SSH carrier document.
# start-again-status and start-again take the request line of prepare. start-again removes the
# family folder's never-started files, with those of a start of its own that didn't finish well (on Linux
# its services too, stopped first), refusing by default; start-again-status writes nothing and takes no
# lock exclusively.
operation=host-install-v1
if [ "$#" -eq 1 ]; then
    case "$1" in
        status) operation=host-install-status-v1 ;;
        update-status) operation=host-update-status-v1 ;;
        update) operation=host-update-v1 ;;
        update-continue) operation=host-update-continue-v1 ;;
        start-again-status) operation=host-start-again-status-v1 ;;
        start-again) operation=host-start-again-v1 ;;
    esac
fi
refuse() {
    case "$operation" in
        host-install-v1|host-install-status-v1)
            printf '{"account_uid":null,"activated":false,"binding_sha256":null,"code":"%s","next":"%s","operation":"%s","prepared":false,"schema_version":1,"source_revision":null,"state":"%s"}\n' "$1" "$2" "$operation" "$3" ;;
        *) case "$1" in invalid_request) ;; *) set -- unavailable "$2" unavailable ;; esac
           printf '{"code":"%s","operation":"%s","schema_version":1,"state":"%s"}\n' "$1" "$operation" "$3" ;;
    esac
}
if [ "$#" -ne 1 ]; then refuse invalid_request stop refused; exit 2; fi
case "$1" in prepare|status|update-status|update|update-continue|start-again-status|start-again) ;; *) refuse invalid_request stop refused; exit 2 ;; esac
exec 3<<'FIXED_OPERATION_PYTHON'
# BEGIN EMBEDDED PYTHON
# Embedded stdlib operation. The shell selects prepare, status or an update action.
import sys
import time
STARTED = time.monotonic()
import os
import pwd
import stat
import json
import re
import hashlib
import platform
import fcntl
import signal
import selectors
import subprocess
import tempfile
import shutil
import configparser
from pathlib import Path

REMOTE = "https://github.com/Claudfather/Claudlobby.git"
FIELDS = {"schema", "purpose", "installation", "data_root", "remote", "ref", "interpreter",
          "interpreter_sha256", "revision", "lock_sha256", "environment_owned", "complete"}
GIT_FLAGS = ["--no-optional-locks", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", "credential.helper=", "-c", "core.askPass=/bin/false", "-c", "http.sslVerify=true",
             "-c", "maintenance.auto=false", "-c", "gc.auto=0"]
BUDGETS = {"prepare": 900, "status": 15, "update-status": 15, "update": 900, "update-continue": 900,
           "start-again-status": 15, "start-again": 120}
UPDATE_ACTIONS = {"update-status": "host-update-status-v1", "update": "host-update-v1",
                  "update-continue": "host-update-continue-v1"}
# Required, then optional, request keys of each update action.
UPDATE_KEYS = {"update-status": ({"schema_version", "expected_uid"},
                                 {"compare_revision", "ingress_node_key", "system_leaf_sha256",
                                  "browser_status_version", "expected_update", "detail_version", "closed_version",
                                  "bots_version"}),
               "update": ({"schema_version", "expected_uid", "expected_installed_revision", "target_revision"},
                          {"closed_version"}),
               "update-continue": ({"schema_version", "expected_uid", "request_id"}, {"closed_version"})}
# The updater's exit, before any dispatch, for an undispatched team preparation:
# continue --expected-request, and apply for that team's own target.
NOT_CONTINUABLE_EXIT = 7
# The updater's exit when apply counted edits in team files that are not in use yet.
EDITS_PENDING_EXIT = 10
# Each update action's refusals; any other code is answered as unavailable (exit 6),
# and a malformed request as invalid_request (exit 2). closed: only for a client that asked with closed_version.
UPDATE_REFUSALS = {"update-status": set(),
                   "update": {"not_prepared", "installed_changed", "already_current", "update_in_progress",
                              "not_forward", "needs_reset", "edits_pending", "closed"},
                   "update-continue": {"not_prepared", "no_such_request", "nothing_to_continue", "not_continuable",
                                       "closed"}}
SHA = re.compile(r"[0-9a-f]{40}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DIGEST = re.compile(r"[0-9a-f]{64}")
NODE_KEY = re.compile(r"nodekey:[0-9a-f]{64}")
MAX_CHILD_OUTPUT = 2 * 1024 * 1024
MAX_BROWSER_STATUS = 32 * 1024
PREPARING = re.compile(r"prepare-[a-z0-9_]{8}")  # the names tempfile.mkdtemp gives a prepare's folder
# The fixed directories this product's own setup guide adds beside a completed
# preparation (commands/owner_setup_consent.py: policy, provider, account).
SETUP_FAMILY = {"host-policy", "provider-bin", "provider-profile"}


class Refusal(Exception):
    def __init__(self, code, state="refused", next_step="stop", exit_code=4, fault=None, ref=None):
        self.code, self.state, self.next_step, self.exit_code = code, state, next_step, exit_code
        self.fault, self.ref = fault, ref  # update-status with detail_version only


def unavailable(code="inspection_unavailable"):
    return Refusal(code, "unavailable", "inspect", 6)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def request(fd, deadline, action=None):
    raw = bytearray()
    limit = min(deadline - 4, time.monotonic() + 5)
    import select
    while True:
        remaining = limit - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise Refusal("invalid_request", exit_code=2)
        part = os.read(fd, 513 - len(raw))
        if not part:
            break
        raw.extend(part)
        if len(raw) > 512:
            raise Refusal("invalid_request", exit_code=2)
    try:
        if not raw.endswith(b"\n") or raw.count(b"\n") != 1 or any(c < 32 or c > 126 for c in raw[:-1]):
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=unique)
        if action in UPDATE_ACTIONS:
            if (not update_request(action, value)
                    or raw != (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")):
                raise ValueError()
            return value
        if (not isinstance(value, dict) or set(value) != {"schema_version", "source_revision", "expected_uid"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or not isinstance(value["source_revision"], str) or not SHA.fullmatch(value["source_revision"])
                or type(value["expected_uid"]) is not int or not 0 < value["expected_uid"] < 2**32 - 1
                or raw != (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")):
            raise ValueError()
        return value
    except (ValueError, TypeError, UnicodeError):
        raise Refusal("invalid_request", exit_code=2) from None


def count(value):
    return type(value) is int and 0 <= value < 2**63


def update_binding(value):
    return (isinstance(value, dict) and isinstance(value.get("request_id"), str)
            and UUID.fullmatch(value["request_id"]) is not None and isinstance(value.get("target"), str)
            and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value["target"]) is not None)


def browser_request(value):
    for key in ("detail_version", "closed_version", "bots_version"):
        if key in value and (type(value[key]) is not int or value[key] != 1 or "browser_status_version" in value):
            return False
    if "browser_status_version" not in value:
        return "expected_update" not in value
    if type(value["browser_status_version"]) is not int or value["browser_status_version"] != 2:
        return False
    if "expected_update" not in value:
        return True
    pin = value["expected_update"]
    return update_binding(pin) and (set(pin) == {"request_id", "target"} or (
        set(pin) == {"request_id", "target", "attempt", "entry_seq"}
        and count(pin["attempt"]) and pin["attempt"] > 0 and count(pin["entry_seq"])))


def update_request(action, value):
    required, optional = UPDATE_KEYS[action]
    return (isinstance(value, dict) and required <= set(value) <= required | optional
            and browser_request(value)
            and type(value["schema_version"]) is int and value["schema_version"] == 1
            and type(value["expected_uid"]) is int and 0 < value["expected_uid"] < 2**32 - 1
            and all(isinstance(value[key], str) and SHA.fullmatch(value[key]) for key in value
                    if key in {"compare_revision", "expected_installed_revision", "target_revision"})
            and ("request_id" not in value or isinstance(value["request_id"], str)
                 and UUID.fullmatch(value["request_id"]) is not None)
            and ("ingress_node_key" not in value or isinstance(value["ingress_node_key"], str)
                 and NODE_KEY.fullmatch(value["ingress_node_key"]) is not None)
            # The settled note is read only for a named node: it binds the node the card ran for.
            and ("system_leaf_sha256" not in value or "ingress_node_key" in value
                 and isinstance(value["system_leaf_sha256"], str)
                 and DIGEST.fullmatch(value["system_leaf_sha256"]) is not None))


def plain_file(path, limit, mode=0o600, owner=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != (os.geteuid() if owner is None else owner)
                or info.st_nlink != 1 or (mode is not None and stat.S_IMODE(info.st_mode) != mode)
                or info.st_mode & 0o022 or info.st_size > limit):
            raise Refusal("existing_installation", next_step="inspect")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise Refusal("existing_installation", next_step="inspect")
        return raw
    finally:
        os.close(fd)


def read_json(path, limit=65536):
    try:
        return json.loads(plain_file(path, limit), object_pairs_hook=unique)
    except (ValueError, TypeError, UnicodeError):
        raise Refusal("existing_installation", next_step="inspect") from None


def directory(path, private=False, create=False):
    if not path.exists() and not path.is_symlink():
        if not create:
            return False
        path.mkdir(mode=0o700)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022
            or (private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700))):
        raise Refusal("existing_installation", next_step="inspect")
    return True


_DARWIN_RUNTIME_SOURCE = r'''
# BEGIN CANONICAL DARWIN RUNTIME PYTHON
"""One source-pinned Apple Silicon macOS15 tool profile; no package manager.

Read-only admission is shared with the preinstall entry through exact embedding.
Only the explicit preinstall prepare/discard operations write the fixed namespace.
Installation schema1, services, provider profiles and personal tools are untouched.
"""
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import platform
import posixpath
import pwd
import re
import shutil
import ssl
import stat
import sys
import tarfile
import tempfile
import time
import urllib.request
import urllib.parse
import uuid

PROFILE_ID = "darwin15-arm64-py31216-git2561-tmux38-jq182-v1"
LIMIT = 16384
ALIASES = {"python3": "../python/bin/python3.12", "git": "../git/bin/git",
           "tmux": "../tmux/bin/tmux", "jq": "../jq/bin/jq"}
# BEGIN FIXED DESCRIPTOR
_DESCRIPTOR = {
    "artifacts": {
        "python": {
            "url": "https://github.com/astral-sh/python-build-standalone/releases/download/20261110/cpython-3.12.16%2B20261110-aarch64-apple-darwin-install_only.tar.gz",
            "sha256": "e956e60bc9465d577ef8062059aa05cd3a2665b4b8678a2ed24e432368330b8f",
            "bytes": 25371130,
            "members": 1700,
            "unpacked_bytes": 66987437,
            "members_sha256": "75d048f97433b041ef51659aa5a2c0545ff440f6143588bdbde2a680a6770887",
            "tree_sha256": "03ae59f570105cc7292b30cdeff01877747cee805513b24296d0faa003738a46"
        },
        "git": {
            "url": "https://github.com/desktop/dugite-native/releases/download/v2.56.1/dugite-native-v2.56.1-238326e-macOS-arm64.tar.gz",
            "sha256": "a882ec6882416b57d212a22bac845ae27944f96cf73453a864f6a12c17863a79",
            "bytes": 63505330,
            "members": 488,
            "unpacked_bytes": 157153052,
            "members_sha256": "6f1be15ddb8afc34b88c6159281e7c93b7f5eb258a43d23307f86c72d6b9801b",
            "tree_sha256": "fcabc6bc008eceb0afcc3b168f678590f9f168acb506cbd90093e2867800e5bf"
        },
        "tmux": {
            "url": "https://github.com/tmux/tmux-builds/releases/download/v3.8/tmux-3.8-macos-arm64.tar.gz",
            "sha256": "ec926bbf28ddf55d0dc7c9791d43e03e251ddab392d763f7fbb38d4b8408d051",
            "bytes": 725788,
            "members": 1,
            "unpacked_bytes": 1877512,
            "members_sha256": "0281fcbee97a4faef725d304ab271c61e0ba0c82d8d5b343fb44f5557288973b",
            "tree_sha256": "b3217e73158027cf09d6ca3ecfc1a217bdb90b967d6fd06209ccb25c8d0ac843"
        },
        "jq": {
            "url": "https://github.com/jqlang/jq/releases/download/jq-1.8.2/jq-macos-arm64",
            "sha256": "2d75340ba57a4b4b4c8708a21c2dc8e958a48aaa8bba13b27f77f6e4c0eca07e",
            "bytes": 841504,
            "members": 0,
            "unpacked_bytes": 0,
            "members_sha256": "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
            "tree_sha256": "260946517edd7da43b09a0a1473a828196af646613914a04c7840439115d4940"
        }
    },
    "python_executable_sha256": "54788b15120aa4f534da3f59b59f46658a9bfdc3d3d9c8b3af1459002e307c90",
    "ca_sha256": "2ef52ad56b4803e264045c915e55c236cbfa045b84b81efefc218a19eb44bd2b"
}
# END FIXED DESCRIPTOR


class RuntimeRefusal(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(value, code):
    if not value:
        raise RuntimeRefusal(code)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _policy():
    return _sha(_canonical({"profile_id": PROFILE_ID, "architecture": "arm64", "minimum_macos": 15,
                           "descriptor": _DESCRIPTOR, "aliases": ALIASES, "file_modes": [0o555, 0o444], "profile_mode": 0o700,
                           "git_helpers": "builtin-links-http-notice-closed-v2", "bytecode_writes": False, "receipt_schema": 1,
                           "root": "runtime/profile", "paths": ["python/bin/python3.12", "git/bin/git", "git/libexec/git-core", "tmux/bin/tmux", "jq/bin/jq", "ca-bundle.pem"]}))


@dataclass(frozen=True)
class RuntimeProfile:
    uid: int
    account: str
    home: Path
    root: Path
    bin: Path
    python: Path
    git: Path
    git_exec_path: Path
    tmux: Path
    jq: Path
    ca_bundle: Path
    policy_sha256: str


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _parents(path, uid):
    for parent in reversed(path.parents):
        info = parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, uid) and not info.st_mode & 0o022, "unsafe_ancestry")


def _identity(*, expected_uid=None, expected_account=None):
    _require(platform.system() == "Darwin" and platform.machine() == "arm64", "unsupported_native_architecture")
    release = platform.mac_ver()[0].split(".")
    _require(release and release[0].isdigit() and int(release[0]) >= 15, "macos15_required")
    uid = os.getuid()
    _require(uid > 0 and uid == os.geteuid() and os.getgid() == os.getegid(), "ordinary_account_required")
    account = pwd.getpwuid(uid)
    _require((expected_uid is None or uid == expected_uid) and
             (expected_account is None or account.pw_name == expected_account), "account_changed")
    home = Path(account.pw_dir)
    _require(home.is_absolute() and str(home) != "/" and str(home.resolve(strict=True)) == str(home)
             and re.fullmatch(r"/[A-Za-z0-9_./-]+", str(home)), "unsupported_account_home")
    _parents(home, uid)
    info = home.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o022, "unsafe_account_home")
    return RuntimeProfile(uid, account.pw_name, home, home, home, home, home, home, home, home, home, _policy())


def _base(identity):
    return identity.home / ".local/share/claudlobby-browser/runtime"


def _profile(identity):
    root = _base(identity) / "profile"
    return RuntimeProfile(identity.uid, identity.account, identity.home, root, root / "bin",
                          root / "python/bin/python3.12", root / "git/bin/git", root / "git/libexec/git-core",
                          root / "tmux/bin/tmux", root / "jq/bin/jq", root / "ca-bundle.pem", _policy())


def _directory(path, uid, mode=None, create=False):
    if create:
        try:
            path.mkdir(mode=mode or 0o700)
            os.chmod(path, mode or 0o700, follow_symlinks=False)
        except FileExistsError:
            pass
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o022
             and (mode is None or stat.S_IMODE(info.st_mode) == mode), "unsafe_directory")
    return info


def _read(path, uid, limit=LIMIT, mode=0o600):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
                 and stat.S_IMODE(info.st_mode) == mode and info.st_size <= limit, "unsafe_file")
        raw = os.read(fd, limit + 1)
        _require(len(raw) <= limit, "oversize_file")
        return raw
    finally:
        os.close(fd)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate_field")
        result[key] = value
    return result


def _load(path, uid, *, mode=0o600):
    try:
        return json.loads(_read(path, uid, mode=mode), object_pairs_hook=_unique)
    except (ValueError, UnicodeError):
        raise RuntimeRefusal("invalid_retained_metadata") from None


def _binding(identity):
    return {"uid": identity.uid, "account": identity.account, "home": str(identity.home), "arch": "arm64",
            "profile_id": PROFILE_ID, "policy_sha256": _policy()}


def _tree(path, uid, *, staged=False):
    _directory(path, uid, 0o755 if staged else 0o555)
    records = []
    for directory, directories, files in os.walk(path, followlinks=False):
        for name in sorted(directories + files):
            child = Path(directory) / name
            relative = child.relative_to(path).as_posix(); info = child.lstat()
            _require(info.st_uid == uid, "foreign_tool_tree")
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(child)
                _safe_link(relative, target)
                records.append({"name": relative, "type": "symlink", "link": target})
                if name in directories:
                    directories.remove(name)
            elif stat.S_ISDIR(info.st_mode):
                _require(stat.S_IMODE(info.st_mode) == (0o755 if staged else 0o555), "unsafe_tool_mode")
                records.append({"name": relative, "type": "directory", "mode": 0o555})
            else:
                mode = stat.S_IMODE(info.st_mode)
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and mode in ((0o644, 0o755) if staged else (0o444, 0o555)), "unsafe_tool_file")
                raw = _read(child, uid, limit=128 * 1024 * 1024, mode=mode)
                records.append({"name": relative, "type": "file", "mode": mode & ~0o222, "sha256": _sha(raw), "bytes": len(raw)})
    return _sha(_canonical(sorted(records, key=lambda row: row["name"])))


def _safe_link(name, target):
    _require(target and not target.startswith("/") and "\\" not in target, "unsafe_archive_link")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
    _require(resolved not in (".", "..") and not resolved.startswith("../"), "unsafe_archive_link")
    return resolved


def _verify_profile(profile, *, staged=False):
    _parents(profile.root, profile.uid)
    _directory(profile.root, profile.uid, 0o700)
    _require({p.name for p in profile.root.iterdir()} == {"python", "git", "tmux", "jq", "bin", "ca-bundle.pem", "receipt.json"}, "foreign_profile_content")
    receipt = _load(profile.root / "receipt.json", profile.uid, mode=0o600 if staged else 0o444)
    _require(type(receipt) is dict and set(receipt) == {"schema_version", "binding", "request_id", "state"}
             and type(receipt["schema_version"]) is int and receipt["schema_version"] == 1 and receipt["binding"] == _binding(profile)
             and receipt["state"] == "ready" and _uuid(receipt["request_id"]), "runtime_receipt_changed")
    for kind, descriptor in _DESCRIPTOR["artifacts"].items():
        _require(_tree(profile.root / kind, profile.uid, staged=staged) == descriptor["tree_sha256"], "runtime_tree_changed")
    _require(_sha(_read(profile.ca_bundle, profile.uid, 1024 * 1024, 0o644 if staged else 0o444)) == _DESCRIPTOR["ca_sha256"], "runtime_ca_changed")
    _directory(profile.bin, profile.uid, 0o755 if staged else 0o555)
    _require({p.name for p in profile.bin.iterdir()} == set(ALIASES), "runtime_alias_changed")
    for name, target in ALIASES.items():
        info = (profile.bin / name).lstat()
        _require(stat.S_ISLNK(info.st_mode) and info.st_uid == profile.uid and os.readlink(profile.bin / name) == target, "runtime_alias_changed")
    return receipt


def admit_profile(*, expected_uid=None, expected_account=None):
    identity = _identity(expected_uid=expected_uid, expected_account=expected_account)
    profile = _profile(identity)
    _require(profile.root.exists() or profile.root.is_symlink(), "runtime_absent")
    _parents(profile.root, profile.uid)
    _verify_profile(profile)
    return profile


def environment(profile):
    # Callers first gate the exact derived browser installation family.
    _verify_profile(profile)
    return {"HOME": str(profile.home), "PATH": str(profile.bin) + ":/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "CLAUDLOBBY_NATIVE_PYTHON": str(profile.python), "TMUX_BIN": str(profile.tmux),
            "GIT_EXEC_PATH": str(profile.git_exec_path), "GIT_TEMPLATE_DIR": str(profile.root / "git/share/git-core/templates"),
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ASKPASS": "/usr/bin/false", "SSH_ASKPASS": "/usr/bin/false", "GIT_SSL_CAINFO": str(profile.ca_bundle),
            "SSL_CERT_FILE": str(profile.ca_bundle), "PIP_CONFIG_FILE": "/dev/null", "PIP_NO_INPUT": "1", "PLANE_EMIT_DISABLED": "1"}


# END DARWIN RUNTIME ADMISSION
# END CANONICAL DARWIN RUNTIME PYTHON
'''

def _darwin_runtime():
    """Load the mechanically shared standalone policy, never mutable app code."""
    import types
    module = types.ModuleType("_claudlobby_fixed_darwin_runtime")
    sys.modules[module.__name__] = module
    exec(compile(_DARWIN_RUNTIME_SOURCE, "<fixed Darwin runtime>", "exec"), module.__dict__)
    return module


def admitted_darwin_profile(expected_uid=None):
    uid = os.geteuid()
    if uid == 0 or uid != os.getuid() or expected_uid is not None and uid != expected_uid:
        raise Refusal("account_changed")
    policy = _darwin_runtime()
    try:
        account = pwd.getpwuid(os.geteuid())
        return policy.admit_profile(expected_uid=expected_uid if expected_uid is not None else os.geteuid(),
                                    expected_account=account.pw_name)
    except policy.RuntimeRefusal as error:
        raise Refusal(error.code) from None


def account_profile(expected_uid):
    if platform.system() == "Darwin":
        return admitted_darwin_profile(expected_uid).home
    uid = os.geteuid()
    if uid == 0 or uid != os.getuid() or uid != expected_uid:
        raise Refusal("account_changed")
    home = Path(pwd.getpwuid(uid).pw_dir)
    if not home.is_absolute() or home.resolve() != home:
        raise Refusal("existing_installation")
    for parent in reversed((home, *home.parents)):
        directory(parent)
    if home.stat().st_uid != uid:
        raise Refusal("existing_installation")
    if platform.system() != "Linux" or platform.machine() not in {"x86_64", "aarch64", "arm64"}:
        raise Refusal("unsupported_platform")
    release = Path("/etc/os-release").resolve()
    fields = {}
    for line in plain_file(release, 8192, mode=None, owner=0).decode("ascii").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key] = value.strip("\"")
    if fields.get("ID") != "ubuntu" or fields.get("VERSION_ID") != "24.04":
        raise Refusal("unsupported_platform")
    return home


def independent_python():
    python = Path(sys.executable).resolve()
    if platform.system() == "Darwin":
        profile = admitted_darwin_profile()
        if python != profile.python or sys.prefix != sys.base_prefix:
            raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)
        return python
    if sys.implementation.name != "cpython" or sys.version_info < (3, 10) or sys.prefix != sys.base_prefix:
        raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)
    trusted_python(python)
    return python


def trusted_python(python):
    # What admits the Ubuntu system Python (owner-guide-v1.sh independent_python's
    # /usr/bin parent and folder checks, then its trusted_executable): a regular
    # executable in a real root-owned /usr/bin, owned by root and writable by
    # nobody else. Its bytes are not part of it.
    folder = Path("/usr/bin").lstat()
    if (python.parent != Path("/usr/bin")
            or not stat.S_ISDIR(folder.st_mode) or folder.st_uid != 0 or folder.st_mode & 0o022):
        raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)
    info = python.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or not os.access(python, os.X_OK)):
        raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)


def fixed_environment(home):
    if platform.system() == "Darwin":
        profile = admitted_darwin_profile()
        if profile.home != home:
            raise Refusal("account_changed")
        environment = _darwin_runtime().environment(profile)
        return {**environment, "PIP_CONFIG_FILE": os.devnull, "PIP_NO_INPUT": "1",
                "PLANE_EMIT_DISABLED": "1", "TMPDIR": str(home / ".local/share/claudlobby-browser/staging")}
    return {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false", "PIP_CONFIG_FILE": os.devnull,
            "PIP_NO_INPUT": "1", "PLANE_EMIT_DISABLED": "1",
            "TMPDIR": str(home / ".local/share/claudlobby-browser/staging")}


def update_environment(home):
    # The update actions' own map, built fresh: the guide script's pinned
    # selectors (owner-guide-v1.sh selectors), so a render reads this
    # computer's own settings, and on Linux the two variables the account's
    # user manager needs, as the guide's profile sets them. Never PLANE_EMIT_DISABLED: a team
    # continued here runs its identity scan in this process.
    family = home / ".local/share/claudlobby-browser"
    selected = {"CLAUDLOBBY_ROOT": str(family / "data"), "CLAUDLOBBY_INSTALLATION": str(family / "install"),
                "CLAUDLOBBY_HOST_SYSTEM_YAML": str(family / "host-policy/system.yaml"),
                "CLAUDE_CONFIG_DIR": str(family / "provider-profile"), "TMPDIR": str(family / "staging"),
                "LANG": "C.UTF-8", "TERM": "dumb", "PYTHONNOUSERSITE": "1"}
    if platform.system() == "Darwin":
        profile = admitted_darwin_profile()
        if profile.home != home:
            raise Refusal("account_changed")
        managed = _darwin_runtime().environment(profile)
        return {**{key: item for key, item in managed.items() if key != "PLANE_EMIT_DISABLED"}, **selected}
    uid = str(os.getuid())
    return {"PATH": "/usr/bin:/bin", "HOME": str(home), **selected,
            "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_RUNTIME_DIR": "/run/user/" + uid, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/" + uid + "/bus",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false", "PIP_CONFIG_FILE": os.devnull,
            "PIP_NO_INPUT": "1"}


class Runner:
    """One owner of finite child groups; the canonical flock follows children."""
    def __init__(self, deadline, descriptors=()):
        self.deadline, self.descriptors = deadline, tuple(descriptors)
        self.active, self.drained, self.tmpdir = {}, True, None

    def remaining(self):
        value = self.deadline - time.monotonic() - 4
        if value <= 0:
            raise unavailable()
        return value

    def stop(self, process):
        # The group was created by this Popen, never discovered from a PID file.
        for number, delay in ((signal.SIGTERM, 1), (signal.SIGKILL, 2)):
            try:
                os.killpg(process.pid, number)
            except ProcessLookupError:
                break
            except PermissionError:
                pass
            end = time.monotonic() + delay
            while time.monotonic() < end:
                process.poll()
                try:
                    os.killpg(process.pid, 0)
                except ProcessLookupError:
                    break
                except PermissionError:
                    # Some kernels report EPERM for an unreaped dying group.
                    # This is not absence: keep polling/reaping within the bound.
                    pass
                time.sleep(0.02)
            else:
                continue
            break
        try:
            process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            self.drained = False
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            self.drained = False
        else:
            self.drained = False

    def __call__(self, arguments, *, env, timeout=300, stdout_limit=None):
        end = time.monotonic() + min(timeout, self.remaining())
        # A prepare's children keep their temporary files inside its own folder.
        env = env if self.tmpdir is None else {**env, "TMPDIR": self.tmpdir}
        process = subprocess.Popen([str(x) for x in arguments], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd="/", env=env,
            pass_fds=self.descriptors, start_new_session=True)
        self.active[process.pid] = process
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        selector = selectors.DefaultSelector()
        for name in buffers:
            pipe = getattr(process, name)
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, name)
        try:
            while selector.get_map() or process.poll() is None:
                left = min(end - time.monotonic(), self.remaining())
                if left <= 0:
                    raise unavailable()
                if not selector.get_map():
                    # Its output is over, so only its end is left. With nothing to
                    # read, select would sleep its whole time over that end.
                    time.sleep(0.01)
                    continue
                for key, _events in selector.select(min(left, 0.2)):
                    block = os.read(key.fileobj.fileno(), 65536)
                    if not block:
                        selector.unregister(key.fileobj)
                    else:
                        output = buffers[key.data]
                        limit = stdout_limit if key.data == "stdout" and stdout_limit is not None else MAX_CHILD_OUTPUT
                        if len(output) + len(block) > limit:
                            raise unavailable()
                        output.extend(block)
            result = subprocess.CompletedProcess(arguments, process.returncode,
                        bytes(buffers["stdout"]), bytes(buffers["stderr"]))
            return result
        finally:
            selector.close()
            # Catch a child that exited but left same-group descendants behind.
            self.stop(process)
            for name in buffers:
                getattr(process, name).close()
            self.active.pop(process.pid, None)
            if not self.drained:
                raise unavailable()

    def close(self):
        for process in list(self.active.values()):
            self.stop(process)
        self.active.clear()


def safe_git_config(source):
    path = source / ".git/config"
    raw = plain_file(path, 65536, mode=None)
    parser = configparser.RawConfigParser(strict=True)
    try:
        parser.read_string(raw.decode("utf-8"))
        allowed = {"repositoryformatversion": {"0"}, "filemode": {"true"}, "bare": {"false"},
                   "logallrefupdates": {"true"}, "ignorecase": {"true", "false"},
                   "precomposeunicode": {"true", "false"}}
        values = dict(parser.items("core"))
        if (parser.sections() != ["core"] or parser.defaults() or not values
                or any(key not in allowed or value not in allowed[key] for key, value in values.items())):
            raise ValueError()
    except (ValueError, UnicodeError, configparser.Error):
        raise Refusal("existing_installation", next_step="inspect") from None
    if any((source / ".git" / name).exists() for name in ("commondir", "objects/info/alternates")):
        raise Refusal("existing_installation", next_step="inspect")


def git(runner, env, source, *arguments, check=True):
    if (source / ".git").exists():
        directory(source / ".git", private=True)
        safe_git_config(source)
        count = 0
        for root, directories, files in os.walk(source / ".git", followlinks=False):
            for name in directories + files:
                path = Path(root) / name
                count += 1
                if (count > 10000 or path.is_symlink() or name.endswith(".lock")
                        or (Path(root).name == "pack" and name.startswith("tmp_"))):
                    raise Refusal("existing_installation", next_step="inspect", fault=(
                        None if count > 10000 or path.is_symlink() else "source_locked"))
    binary, flags = git_tool()
    value = runner([str(binary), *flags, "-C", str(source), *arguments], env=env,
                   timeout=15 if arguments[0] != "fetch" else 300)
    if check and value.returncode:
        raise unavailable()
    return value


def git_tool():
    if platform.system() == "Darwin":
        profile = admitted_darwin_profile()
        return profile.git, ["core.askPass=/usr/bin/false" if item == "core.askPass=/bin/false" else item for item in GIT_FLAGS]
    return Path("/usr/bin/git"), GIT_FLAGS


def git_available():
    if platform.system() == "Darwin":
        admitted_darwin_profile()
        return
    path = Path("/usr/bin/git").resolve()
    if not path.is_file():
        raise Refusal("prerequisite_missing", "unavailable", exit_code=6)
    info = path.stat()
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)


def binding(install, data, revision, python):
    return {"schema": 1, "purpose": "installation-preparation-only", "installation": str(install),
            "data_root": str(data), "remote": REMOTE, "ref": revision, "interpreter": str(python),
            "interpreter_sha256": digest(python)}


def bound(expected):
    return hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()


def receipt(path, expected):
    value = read_json(path)
    # The managed Mac Python keeps its byte pin. The Ubuntu /usr/bin Python is
    # admitted by independent_python instead: security updates replace it, so
    # its bytes are not compared and inspect keeps the digest recorded here.
    pinned = {key: item for key, item in expected.items()
              if key != "interpreter_sha256" or platform.system() == "Darwin"}
    if (not isinstance(value, dict) or set(value) != FIELDS
            or not isinstance(value["interpreter_sha256"], str) or not DIGEST.fullmatch(value["interpreter_sha256"])
            or any(value.get(key) != item for key, item in pinned.items())
            or type(value["schema"]) is not int or type(value["complete"]) is not bool
            or type(value["environment_owned"]) is not bool
            or value["revision"] not in (None, expected["ref"])
            or (value["lock_sha256"] is not None and
                (not isinstance(value["lock_sha256"], str) or not DIGEST.fullmatch(value["lock_sha256"])))
            or (value["revision"] is None and (value["complete"] or value["environment_owned"]
                                              or value["lock_sha256"] is not None))
            or (value["environment_owned"] and value["lock_sha256"] is None)
            or (value["complete"] and not value["environment_owned"])):
        raise Refusal("identity_changed", next_step="inspect")
    return value


def lock_open(path, create, exclusive, record=False):
    flags = os.O_RDWR if exclusive else os.O_RDONLY
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0), 0o600)
    try:
        info, actual = os.fstat(descriptor), path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or (info.st_size and not record)
                or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)):
            raise Refusal("existing_installation", next_step="inspect")
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal("preparation_in_progress", "busy", "inspect") from None
        try:
            actual = path.lstat()  # The name may have moved before the lock was ours.
        except FileNotFoundError:
            actual = None
        if actual is None or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino):
            raise Refusal("preparation_in_progress", "busy", "inspect")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def data_check(data, *, complete=False):
    if not directory(data, private=True):
        if complete:
            raise Refusal("identity_changed", next_step="inspect")
        return
    if {p.name for p in data.iterdir()} - {"state"}:
        raise Refusal("existing_installation", next_step="inspect")
    state = data / "state"
    if state.exists() or state.is_symlink():
        directory(state, private=True)
        if {p.name for p in state.iterdir()} - {"runtime-use.lock"}:
            raise Refusal("existing_installation", next_step="inspect")
        runtime = state / "runtime-use.lock"
        if runtime.exists() or runtime.is_symlink():
            descriptor = lock_open(runtime, False, True)
            os.close(descriptor)
        elif complete:
            raise Refusal("identity_changed", next_step="inspect")
    elif complete:
        raise Refusal("identity_changed", next_step="inspect")


def in_use_data_check(data):
    # Setup has gone on since preparation. The skeleton that completion created
    # must still be there, checked by metadata alone; what setup and the app
    # have added under it is theirs and is neither read nor locked here.
    state = data / "state"
    if not directory(data, private=True) or not directory(state, private=True):
        raise Refusal("identity_changed", next_step="inspect")
    try:
        info = (state / "runtime-use.lock").lstat()
    except FileNotFoundError:
        raise Refusal("identity_changed", next_step="inspect") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size):
        raise Refusal("existing_installation", next_step="inspect")


def paths(home, create=False, in_use=False):
    for path in (home / ".local", home / ".local/share"):
        if not directory(path, create=create):
            return None
    family = home / ".local/share/claudlobby-browser"
    if not directory(family, private=True, create=create):
        return None
    allowed = {"install", "data", "staging"}
    if platform.system() == "Darwin":
        profile = admitted_darwin_profile()
        if profile.root != family / "runtime/profile":
            raise Refusal("identity_changed", next_step="inspect")
        allowed.add("runtime")
    later = {p.name for p in family.iterdir()} - allowed
    # Status alone may see the fixed directories setup adds beside a completed
    # preparation. Prepare refuses them, and any other name refuses for both.
    if later - (SETUP_FAMILY if in_use else set()):
        raise Refusal("existing_installation", next_step="inspect")
    for name in later:
        directory(family / name, private=True)
    install, data, staging = (family / name for name in ("install", "data", "staging"))
    for path in (install, data, staging):
        directory(path, private=True, create=create)
    return install, data, staging


def setup_started(family, data, staging, spare=None):
    # Names only: anything beyond the inactive skeleton a preparation leaves.
    # The state directory is admitted before it is listed, so a link is never followed.
    state = data / "state"
    return bool(names(family) & SETUP_FAMILY or names(staging) - {getattr(spare, "name", None)}
                or names(data) - {"state"}
                or directory(state, private=True) and names(state) - {"runtime-use.lock"})


def contents_check(install, data, staging, spare=None):
    data_check(data)
    if names(staging) - {getattr(spare, "name", None)}:
        raise Refusal("existing_installation", next_step="inspect")


def staging_record(install, data, folder, revision):
    info = folder.lstat()
    return {"schema": 1, "purpose": "installation-preparation-staging", "uid": os.geteuid(),
            "installation": str(install), "data_root": str(data), "revision": revision,
            "device": info.st_dev, "inode": info.st_ino}


def left_preparation(install, data, staging, revision):
    # The one folder an interrupted prepare left in staging, or None. It is
    # admitted only by its own evidence: a mkdtemp name, a real directory of this
    # account, mode 0700, on staging's device, holding the record that prepare
    # wrote before any child ran. The record names this account, installation,
    # data root, folder device and inode, and the request's revision (any full
    # commit before a receipt exists). A folder whose record is still empty, or
    # gone, holds nothing else. Anything else is uncertain and stays.
    try:
        found = names(staging)
        folder = staging / found.pop() if len(found) == 1 else None
        if folder is None or not PREPARING.fullmatch(folder.name):
            return None
        info = folder.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700 or info.st_dev != staging.lstat().st_dev):
            return None
        inside = names(folder)
        if inside and "request.json" not in inside:
            return None
        raw = plain_file(folder / "request.json", 4096) if inside else b""
        if not raw:
            return folder if inside <= {"request.json"} else None
        recorded = json.loads(raw).get("revision")
        if (raw == json.dumps(staging_record(install, data, folder, recorded), sort_keys=True).encode()
                and type(recorded) is str and SHA.fullmatch(recorded)
                and (recorded == revision or not os.path.lexists(install / "preparation.json"))):
            return folder
    except Refusal as error:
        if error.code != "existing_installation":  # the deadline's own refusal still ends the run
            raise
    except (OSError, ValueError, TypeError, UnicodeError, AttributeError):
        pass
    return None


def discard(folder):
    # The record goes last, so an interruption here still leaves the evidence.
    for entry in folder.iterdir():
        if entry.name != "request.json":
            if stat.S_ISDIR(entry.lstat().st_mode):
                shutil.rmtree(entry)
            else:
                entry.unlink()
    if os.path.lexists(folder / "request.json"):
        (folder / "request.json").unlink()
    folder.rmdir()


def claim_paths(home):
    for path in (home / ".local", home / ".local/share", home / ".local/share/claudlobby-browser",
                 home / ".local/share/claudlobby-browser/install"):
        directory(path, private="claudlobby-browser" in path.parts, create=True)


def names(path):
    return {p.name for p in path.iterdir()} if path.exists() else set()


def source_check(source, expected, runner, env, incomplete=False):
    directory(source, private=True)
    if not directory(source / ".git", private=True):
        raise Refusal("source_mismatch", next_step="inspect")
    git_available()
    top = git(runner, env, source, "rev-parse", "--show-toplevel").stdout.decode().strip()
    if top != str(source):
        raise Refusal("source_mismatch")
    head = git(runner, env, source, "rev-parse", "--verify", "HEAD^{commit}", check=False)
    if head.returncode:
        if not incomplete:
            raise Refusal("source_mismatch")
    elif head.stdout.decode().strip() != expected:
        raise Refusal("source_mismatch")
    if git(runner, env, source, "status", "--porcelain=v1", "--untracked-files=all",
           "--ignore-submodules=none").stdout:
        raise Refusal("source_mismatch")
    if git(runner, env, source, "rev-parse", "--verify", "HEAD^{commit}", check=False).stdout != head.stdout:
        raise Refusal("source_mismatch")


def startup_files_safe(environment):
    # Narrow admission for retained incomplete environments, not a general
    # defense against arbitrary same-UID/root modification. Preserve the known
    # ensurepip setuptools shim used by CPython 3.10/3.11; unknown hooks stop.
    lib = environment / "lib"
    def private_directory(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o700)
    if not private_directory(lib):
        return False
    expected = "python" + str(sys.version_info.major) + "." + str(sys.version_info.minor)
    if {path.name for path in lib.iterdir()} != {expected}:
        return False
    version = lib / expected
    site = version / "site-packages"
    if not private_directory(version) or not private_directory(site):
        return False
    for path in site.iterdir():
        if (path.name in {"sitecustomize", "usercustomize"}
                or path.name.startswith(("sitecustomize.", "usercustomize.")) or path.suffix == ".pth"):
            if (path.name != "distutils-precedence.pth" or path.is_symlink()
                    or not path.is_file() or path.stat().st_size > 4096
                    or digest(path) != "2638ce9e2500e572a5e0de7faed6661eb569d1b696fcba07b0dd223da5f5d224"):
                return False
    return True


def environment_check(environment, python, runner, env):
    # Read identity metadata and the independently pinned interpreter only.
    # Never start managed Python/site initialization merely to inspect status.
    directory(environment, private=True)
    directory(environment / "bin", private=True)
    entry = environment / "bin/python"
    if not entry.exists() or entry.resolve() != python:
        raise Refusal("identity_changed", next_step="inspect")
    config = {}
    for line in plain_file(environment / "pyvenv.cfg", 8192, mode=None).decode("utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            if key.strip() in config:
                raise Refusal("identity_changed", next_step="inspect")
            config[key.strip()] = value.strip()
    if (config.get("home") != str(python.parent) or config.get("include-system-site-packages") != "false"
            or not config.get("version", "").startswith(str(sys.version_info.major) + "." + str(sys.version_info.minor) + ".")
            or ("executable" in config and Path(config["executable"]).resolve() != python)):
        raise Refusal("identity_changed", next_step="inspect")
    if (environment / "pip.conf").exists() or (environment / "pip.conf").is_symlink():
        raise Refusal("existing_installation", next_step="inspect")


def inspect(install, data, expected, python, runner, env, in_use=False):
    allowed = {"preparation.lock", "preparation.json", "installation.json", "src", "env", "bin", "cache"}
    if {p.name for p in install.iterdir()} - allowed:
        raise Refusal("existing_installation", next_step="inspect")
    record = install / "preparation.json"
    if not record.exists() and not record.is_symlink():
        if in_use or {p.name for p in install.iterdir()} - {"preparation.lock"} or names(data):
            raise Refusal("existing_installation", next_step="inspect")
        return None
    state = receipt(record, expected)
    # The binding reported and resumed is the one recorded at preparation.
    expected["interpreter_sha256"] = state["interpreter_sha256"]
    if in_use:
        # Later state beside anything but this exact completed preparation is
        # unknown: never adopted, and never read as fresh or incomplete.
        if not state["complete"]:
            raise Refusal("existing_installation", next_step="inspect")
        in_use_data_check(data)
    else:
        # Completion requires the original inactive launcher skeleton. Inspect it
        # before prepare can create any missing data/staging paths. Never repair
        # completed state loss or reinterpret it as a fresh/incomplete preparation.
        data_check(data, complete=state["complete"])
    identity = read_json(install / "installation.json", 4096)
    if identity != {"schema": 1, "data_root": str(data)} or type(identity.get("schema")) is not int:
        raise Refusal("identity_changed", next_step="inspect")
    source = install / "src"
    if source.exists() or source.is_symlink():
        if (not (source / ".git").exists() and not (source / ".git").is_symlink()
                and state["revision"] is None and directory(source, private=True) and not names(source)):
            pass
        else:
            source_check(source, expected["ref"], runner, env, incomplete=not state["complete"])
    elif state["revision"] is not None:
        raise Refusal("source_mismatch", next_step="inspect")
    if state["lock_sha256"] is not None:
        content = git(runner, env, source, "show", expected["ref"] + ":requirements-runtime.lock").stdout
        if (hashlib.sha256(content).hexdigest() != state["lock_sha256"]
                or plain_file(source / "requirements-runtime.lock", 1024 * 1024, mode=None) != content):
            raise Refusal("identity_changed", next_step="inspect")
    cache = install / "cache"
    if cache.exists() or cache.is_symlink():
        directory(cache, private=True)
        if names(cache) - {"bootstrap-wheels", "bootstrap-requirements.lock"} or state["lock_sha256"] is None:
            raise Refusal("existing_installation", next_step="inspect")
        frozen = cache / "bootstrap-requirements.lock"
        if frozen.exists() or frozen.is_symlink():
            if hashlib.sha256(plain_file(frozen, 1024 * 1024)).hexdigest() != state["lock_sha256"]:
                raise Refusal("identity_changed", next_step="inspect")
        wheels = cache / "bootstrap-wheels"
        if wheels.exists() or wheels.is_symlink():
            directory(wheels, private=True)
            for wheel in wheels.iterdir():
                if wheel.suffix != ".whl":
                    raise Refusal("existing_installation", next_step="inspect")
                # Metadata only; dependency hashes were checked by preparation.
                info = wheel.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1 or info.st_mode & 0o022):
                    raise Refusal("existing_installation", next_step="inspect")
    environment = install / "env"
    if environment.exists() or environment.is_symlink():
        if not state["environment_owned"]:
            raise Refusal("existing_installation", next_step="inspect")
        environment_check(environment, python, runner, env)
        if not state["complete"] and not startup_files_safe(environment):
            raise Refusal("existing_installation", next_step="inspect")
    elif state["complete"]:
        raise Refusal("identity_changed", next_step="inspect")
    entries = install / "bin"
    if entries.exists() or entries.is_symlink():
        directory(entries, private=True)
        # Status alone may see the one job definition this installation's updater
        # keeps beside its entry (update_job.py, update_job_label), checked by
        # metadata only: never read or adopted. Prepare refuses it, and any other name.
        job = ("com.claudlobby.update." + hashlib.sha256(str(install).encode()).hexdigest()[:16]
               + (".plist" if platform.system() == "Darwin" else ".service"))
        later = {p.name for p in entries.iterdir()} - {"claudlobby", "claudlobby-update"}
        if later - ({job} if in_use else set()):
            raise Refusal("existing_installation", next_step="inspect")
        if later:
            try:
                info = (entries / job).lstat()
            except FileNotFoundError:
                raise Refusal("identity_changed", next_step="inspect") from None
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o644 or info.st_size > 8192):
                raise Refusal("existing_installation", next_step="inspect")
        for name in ("claudlobby", "claudlobby-update"):
            path = entries / name
            if path.exists() or path.is_symlink():
                module = "claudlobby/git_update.py"
                if name == "claudlobby":
                    launchers = ("claudlobby/standalone/installation.py", "claudlobby/installation.py")
                    tracked = git(runner, env, source, "ls-tree", "--name-only", expected["ref"], "--", *launchers).stdout.decode().splitlines()
                    if len(tracked) != 1 or tracked[0] not in launchers:
                        raise Refusal("source_mismatch", next_step="inspect")
                    module = tracked[0]
                if plain_file(path, 1024 * 1024, 0o755) != ("#!" + str(python) + "\n").encode() + plain_file(source / module, 1024 * 1024, mode=None):
                    raise Refusal("identity_changed", next_step="inspect")
            elif state["complete"]:
                raise Refusal("identity_changed", next_step="inspect")
    elif state["complete"]:
        raise Refusal("identity_changed", next_step="inspect")
    return state


def left_unfinished(install):
    # Only the copy that stays downloads the history and unpacks pip, so only
    # there can these two fail. What a cut-off download leaves is of no use to
    # git, and git() above would take it for a Git still at work, for good. Git
    # fills FETCH_HEAD once a download is whole, and then something else is wrong.
    receipt = install / "preparation.json"
    if receipt.exists() and read_json(receipt).get("revision") is None:
        pack, fetched = install / "src/.git/objects/pack", install / "src/.git/FETCH_HEAD"
        if pack.resolve() != pack or fetched.exists() and fetched.stat().st_size:
            return None
        for part in pack.glob("tmp_*"):
            part.unlink()
        return unavailable()
    if (install / "env/pyvenv.cfg").exists() and not (install / "env/bin/pip").exists():
        return Refusal("prerequisite_unusable", "unavailable", exit_code=6)
    return None


def stage_and_prepare(install, data, staging, expected, python, runner, env, lock):
    temporary = Path(tempfile.mkdtemp(prefix="prepare-", dir=staging))
    identity = temporary.stat()
    try:
        # The evidence a later prepare needs to remove this folder if this one is killed.
        body = json.dumps(staging_record(install, data, temporary, expected["ref"]), sort_keys=True).encode()
        record = os.open(temporary / "request.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            if os.write(record, body) != len(body):
                raise OSError("the staging record was not written whole")
        finally:
            os.close(record)
        (temporary / "tmp").mkdir(mode=0o700)
        runner.tmpdir = str(temporary / "tmp")
        # Does this Python make an environment that works? Without pip: unpacking
        # that is nearly all of the time, and the environment that stays does it.
        probe = temporary / "probe"
        value = runner([str(python), "-I", "-m", "venv", "--without-pip", str(probe)], env=env)
        if value.returncode:
            raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)
        value = runner([str(probe / "bin/python"), "-I", "-B", "-c",
            "import ssl,encodings,plistlib,sys; assert sys.prefix != sys.base_prefix"], env=env)
        if value.returncode:
            raise Refusal("prerequisite_unusable", "unavailable", exit_code=6)
        source = temporary / "source"
        source.mkdir(mode=0o700)
        git(runner, env, source, "init", "--quiet", ".")
        # This copy is only checked, imported and removed. The one that stays
        # fetches the history, which updates need.
        git(runner, env, source, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "--", REMOTE,
            expected["ref"])
        fetched = git(runner, env, source, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.decode().strip()
        if fetched != expected["ref"]:
            raise Refusal("source_mismatch", next_step="inspect")
        git(runner, env, source, "checkout", "--detach", fetched)
        source_check(source, expected["ref"], runner, env)
        # Import only after exact Git pin, plain config and clean-tree checks.
        if any(name == "claudlobby" or name.startswith("claudlobby.") for name in sys.modules):
            raise Refusal("identity_changed", next_step="inspect")
        sys.path.insert(0, str(source))
        try:
            from claudlobby.bootstrap import prepare_git_installation
            prepare_git_installation(install, data, remote=REMOTE, ref=expected["ref"],
                interpreter=python, _preparation_lock_fd=lock, _browser_runner=runner)
        except BaseException as error:
            refusal = left_unfinished(install) if runner.drained else None
            # bootstrap's own refusal is a ValueError. A time limit keeps its answer.
            if refusal is not None and isinstance(error, ValueError):
                raise refusal from None
            raise
        finally:
            sys.path.pop(0)
    finally:
        runner.tmpdir = None
        if runner.drained and temporary.exists():
            current = temporary.lstat()
            if (not stat.S_ISDIR(current.st_mode) or current.st_uid != os.geteuid()
                    or (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)):
                raise Refusal("existing_installation", next_step="inspect")
            discard(temporary)


def execute(action, value, deadline):
    descriptors = []
    runner = Runner(deadline)
    uid, revision, binding_hash, expected = None, None, None, None
    try:
        home = account_profile(value["expected_uid"])
        uid, revision = value["expected_uid"], value["source_revision"]
        python = independent_python()
        env = fixed_environment(home)
        family = home / ".local/share/claudlobby-browser"
        install, data, staging = (family / name for name in ("install", "data", "staging"))
        foreign = shutil.which("claudlobby", path=os.environ.get("PATH", ""))
        if foreign and Path(foreign) != install / "bin/claudlobby":
            raise Refusal("existing_installation")
        current = paths(home, in_use=action == "status")
        expected = binding(install, data, revision, python)
        binding_hash = bound(expected)
        if action == "status" and (current is None or not (install / "preparation.lock").exists()):
            if current is not None and (names(install) or names(data) or names(staging)
                                        or names(family) & SETUP_FAMILY):
                raise Refusal("existing_installation", next_step="inspect")
            return "absent", "none", "inspect", False, revision, uid, binding_hash
        if action == "prepare":
            git_available()
            try:
                import ssl
                import venv
                import ensurepip
            except ImportError:
                raise Refusal("prerequisite_missing", "unavailable", exit_code=6) from None
            claim_paths(home)
        lock = lock_open(install / "preparation.lock", action == "prepare", action == "prepare")
        descriptors.append(lock)
        runner.descriptors = tuple(descriptors)
        # Only lock-path ancestors precede this flock. Staging/data creation
        # and all network or child work stay under its exclusive ownership.
        paths(home, in_use=action == "status")
        # Read-only status tells a completed preparation that setup has since
        # used from unknown state. Prepare keeps requiring the untouched skeleton.
        # An interrupted prepare's own folder is not setup's use, and the next
        # prepare removes it once nothing is refused.
        spare = left_preparation(install, data, staging, revision)
        in_use = action == "status" and setup_started(family, data, staging, spare)
        if not in_use:
            contents_check(install, data, staging, spare)
        state = inspect(install, data, expected, python, runner, env, in_use=in_use)
        binding_hash = bound(expected)
        if action == "status":
            if state is None:
                return "absent", "none", "inspect", False, revision, uid, binding_hash
            if state["complete"]:
                return ("recorded_in_use" if in_use else "recorded_complete", "none", "continue_onboarding", True,
                        revision, uid, binding_hash)
            return "incomplete", "preparation_incomplete", "resume_same", False, revision, uid, binding_hash
        if spare is not None:
            if left_preparation(install, data, staging, revision) != spare:
                raise Refusal("existing_installation", next_step="inspect")
            discard(spare)
        if state is None or not state["complete"]:
            directory(data, private=True, create=True)
            directory(staging, private=True, create=True)
            stage_and_prepare(install, data, staging, expected, python, runner, env, lock)
            observed = inspect(install, data, expected, python, runner, env)
            if observed is None or not observed["complete"]:
                raise unavailable("preparation_incomplete")
            binding_hash = bound(expected)
        return "prepared", "none", "continue_onboarding", True, revision, uid, binding_hash
    except Refusal as error:
        error.identity = (revision, uid, binding_hash if expected is None else bound(expected))
        raise
    except Exception:
        error = Refusal("preparation_refused", "refused", "inspect")
        error.identity = (revision, uid, binding_hash if expected is None else bound(expected))
        raise error from None
    finally:
        runner.close()
        for descriptor in reversed(descriptors):
            os.close(descriptor)


BINDING_KEYS = ("schema", "purpose", "installation", "data_root", "remote", "ref", "interpreter",
                "interpreter_sha256")
PHASES = {"prepare", "quiesce", "git", "environment", "publish", "migrate", "commit", "restore", "done"}
# The updater's own stages, a stage error names one of them; the stages that work
# through units and the field a finished unit sets; how a job run ended.
STAGES = {"authorize", "observe-notice", "retire-render", "render", "connectors", "prepare", "conversion-check", "check-inputs",
          "quiesce", "quiet", "publish", "restore"}
UNIT_FIELDS = {"quiesce": "stop", "restore": "restore"}
RUNNERS = {"pending", "entered", "finished"}
OUTCOMES = {"finished", "unfinished", "refused"}
# Asked with bots_version: what the updater's record says of each bot that the start or update is to have
# running, and the form of a team's or a bot's own short name.
BOT_STATES = {"up", "not_yet", "failed"}
BOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def installed(home, python, runner, env):
    # A completed preparation as setup and the updater have left it. Its receipt
    # is checked against itself, never against a revision a client sent; the
    # installed revision is whatever the updater moved the checkout to. Holds
    # the preparation lock shared for these reads only.
    family = home / ".local/share/claudlobby-browser"
    install, data, staging = (family / name for name in ("install", "data", "staging"))
    current = paths(home, in_use=True)
    if current is None or not (install / "preparation.lock").exists():
        if current is not None and (names(install) or names(data) or names(staging) or names(family) & SETUP_FAMILY):
            raise Refusal("existing_installation", next_step="inspect")
        return None
    lock = lock_open(install / "preparation.lock", False, False)
    try:
        paths(home, in_use=True)
        record = install / "preparation.json"
        if not record.exists() and not record.is_symlink():
            raise Refusal("not_prepared")
        value = read_json(record)
        if not isinstance(value, dict) or not isinstance(value.get("ref"), str) or not SHA.fullmatch(value["ref"]):
            raise Refusal("identity_changed", next_step="inspect")
        state = receipt(record, binding(install, data, value["ref"], python))
        if not state["complete"]:
            raise Refusal("not_prepared", ref=value["ref"])
        touched = setup_started(family, data, staging, left_preparation(install, data, staging, value["ref"]))
        if touched:
            in_use_data_check(data)
        else:
            data_check(data, complete=True)
        if read_json(install / "installation.json", 4096) != {"schema": 1, "data_root": str(data)}:
            raise Refusal("identity_changed", next_step="inspect")
        source = install / "src"
        directory(source, private=True)
        if not directory(source / ".git", private=True):
            raise Refusal("source_mismatch", next_step="inspect")
        git_available()
        head = git(runner, env, source, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip()
        if not SHA.fullmatch(head):
            raise Refusal("source_mismatch", next_step="inspect")
        directory(install / "bin", private=True)
        for name in ("claudlobby", "claudlobby-update"):
            if not plain_file(install / "bin" / name, 1024 * 1024, 0o755).startswith(("#!" + str(python) + "\n").encode()):
                raise Refusal("identity_changed", next_step="inspect")
        setup = ("started" if os.path.lexists(data / "state/config.json") else "in_use" if touched else "untouched")
        return {"receipt": state, "head": head, "setup": setup, "install": install, "data": data, "source": source,
                "binding": bound({key: state[key] for key in BINDING_KEYS}),
                "interpreter": interpreter_status(state, python)}
    finally:
        os.close(lock)


def interpreter_status(state, python):
    # The managed Mac Python keeps its byte pin. The Ubuntu /usr/bin Python is
    # admitted by trust, as receipt() and prepare admit it: a security update
    # replaces its bytes and leaves nothing for the owner to approve again.
    # Reached only after independent_python and receipt() admitted it, so
    # "changed" is a defensive fallback: an untrusted Linux interpreter refuses
    # prerequisite_unusable first, and replaced Mac bytes identity_changed.
    if platform.system() == "Darwin":
        return "same" if digest(python) == state["interpreter_sha256"] else "changed"
    try:
        trusted_python(python)
    except Refusal:
        return "changed"
    return "same" if state["interpreter"] == str(python) else "changed"


def progress(record, dispatch, now):
    # Where the update is, from the record alone and this computer's clock; nothing
    # looks at the native job. A key the updater did not write, or wrote in another
    # shape, reads as null or false and refuses nothing.
    error = record.get("stage_error")
    named = error.get("stage") if isinstance(error, dict) else None
    stage = None if not error else named if isinstance(named, str) and named in STAGES else "other"
    units, field, consumers = None, UNIT_FIELDS.get(record["phase"]), record.get("consumers")
    if field and isinstance(consumers, dict) and consumers:
        # A unit with a restore error has not finished: the updater's own count.
        units = {"done": sum(isinstance(row, dict) and row.get(field) == "done" and "restore_error" not in row
                             for row in consumers.values()), "total": len(consumers)}
    state = dispatch.get("state") if isinstance(dispatch, dict) else None
    attempt = dispatch.get("attempt") if isinstance(dispatch, dict) else None
    clock = record.get("job_clock") if isinstance(record.get("job_clock"), dict) else {}
    def age(key):
        at = clock.get(key)
        return max(0, int(now) - at) if type(at) is int else None
    outcome = record.get("job_outcome")
    # Only the outcome of the current dispatch speaks for it; with no dispatch, none does.
    outcome = (outcome["result"] if isinstance(outcome, dict) and isinstance(outcome.get("result"), str)
               and outcome["result"] in OUTCOMES and type(attempt) is int and outcome.get("attempt") == attempt
               else None)
    waits = record.get("runtime_waits")
    latest = waits[-1] if isinstance(waits, list) and waits else None
    errors = record.get("health_errors") or {}
    return {"stage": stage, "units": units, "runner": state if isinstance(state, str) and state in RUNNERS else "none",
            "pending_seconds": age("pending_at"), "entered_seconds": age("entered_at"), "outcome": outcome,
            "waiting": isinstance(record.get("runtime_wait"), dict),
            "runtime_busy": isinstance(latest, dict) and latest.get("outcome") == "refused",
            "unhealthy_units": len(errors)}


def summary(record, now=None):
    # The update record as `host update status --full --json` prints it, in the names a client reads.
    if record is None:
        return None
    if (not update_binding(record) or record.get("phase") not in PHASES
            or type(record.get("maintenance")) is not bool or not isinstance(record.get("health_errors") or {}, dict)):
        raise Refusal("unavailable", "unavailable", "inspect", 6)
    scope, dispatch = record.get("initialization_scope"), record.get("job_dispatch")
    kind = ("addition" if record.get("addition_scope") is not None else "update" if not isinstance(scope, dict)
            else "first_team" if scope.get("manifests") else "start")
    errors = record.get("health_errors") or {}
    found = progress(record, dispatch, time.time() if now is None else now)
    # Stopped, by the record alone: a job that ended or was refused before the
    # update was done, a stage error, or done with health errors.
    failed = bool(record.get("stage_error") or record["phase"] == "done" and errors
                  or isinstance(dispatch, dict) and dispatch.get("state") == "finished" and record["phase"] != "done"
                  or found["outcome"] in {"unfinished", "refused"} and record["phase"] != "done")
    # refused_edit: a reviewed configuration edit the updater refused before it
    # changed anything (its record rules: done, nothing committed, no consent), so
    # the installation stays on its last good install.
    return {"request_id": record["request_id"], "kind": kind, "phase": record["phase"], "target": record["target"],
            "maintenance": record["maintenance"], "dispatched": dispatch is not None, "failed": failed,
            "health_errors": sorted(errors), **found, "refused_edit": record.get("mission_refused") is True}


def unfinished(update):
    # Core's own rule: not done, or done with health errors.
    return update is not None and (update["phase"] != "done" or bool(update["health_errors"]))


def undispatched_team(update):
    # A Preview, a prepared first team or a prepared addition: only a Launch dispatches it.
    return update["kind"] in {"first_team", "addition"} and not update["dispatched"]


def update_refusal(update, head, shown, target, started):
    if head != shown:
        return "installed_changed"
    if unfinished(update):
        # The same target in flight is asked for again: apply attaches or continues.
        return "update_in_progress" if undispatched_team(update) or update["target"] != target else None
    if head == target:
        return "already_current"
    return None if started else "needs_reset"


def continue_refusal(update, request_id):
    if update is None or update["request_id"] != request_id:
        return "no_such_request"
    if not unfinished(update):
        return "nothing_to_continue"
    return "not_continuable" if undispatched_team(update) else None


def closed_notes(data):
    # What the updater keeps of each update that was closed, by its request id. A note that is
    # not whole, or not the updater's own, is left out: it never costs the answer.
    notes = {}
    try:
        names = os.listdir(data / "state/closed-updates")
    except OSError:
        return notes
    for name in names:
        try:
            note = json.loads(plain_file(data / "state/closed-updates" / name, 65536), object_pairs_hook=unique)
        except (Refusal, OSError, ValueError, RecursionError):
            continue
        if update_binding(note) and name == note["request_id"] + ".json" and count(note.get("at")):
            notes[note["request_id"]] = note
    return notes


# Files on the computer that an update doesn't take in unseen, by the sentence of update_entry.py that refuses it.
CHANGED_FILES = {"account_changed": "The selected Claude account or its settings.json changed.",
                 "files_changed": "local files changed since publication."}
# Where nobody can say what changed, a person has to look. An updater from before `needs_yes` leaves only these words.
UNTOLD = "nobody can say"


def closed_since(notes, update):
    # The updater's own rule: an update that closed itself after the one on record, which then
    # reads as done. None again as soon as another update is asked for.
    if unfinished(update):
        return None
    stands = None if update is None else update["request_id"]
    last = max((note for note in notes.values() if note.get("stands", "") == stands),
               key=lambda note: note["at"], default=None)
    if last is None or last.get("by_itself") is not True:
        return None
    reason = str(last.get("reason"))
    changed = next((why for why, words in CHANGED_FILES.items() if words in reason), "refused")
    refused = "needs_yes" if last.get("needs_yes") is True or UNTOLD in reason else changed
    return {"request_id": last["request_id"], "target": last["target"], "at": last["at"],
            "kind": "addition" if last.get("addition") is True else "update",
            "why": refused if last.get("refused") is True else "timed_out"}


def launch(runner, env, python, found, *arguments, timeout=15):
    # The stable launcher, as the guide script starts it; host update goes round maintenance.
    projected = arguments[:2] in (("status", "--browser-status"), ("status", "--browser-status-v2"))
    return runner([python, "-I", "-S", "-B", found["install"] / "bin/claudlobby", "--root", found["data"],
                   "host", "update", *arguments], env=env, timeout=timeout,
                  stdout_limit=MAX_BROWSER_STATUS if projected else None)


def unsupported_status_option(result, option):
    # argparse also exits 2 for other errors. Only its rejection of the exact
    # status option permits an older read. Never return the diagnostic.
    diagnostic = b"claudlobby-update: error: unrecognized arguments: " + option.encode("ascii")
    return (result.returncode == 2 and not result.stdout
            and (result.stderr or b"").startswith(b"usage: claudlobby-update ")
            and result.stderr.splitlines()[-1] == diagnostic)


def listed_bots(value):
    # The updater's own list of the bots that the start or update is to have running, in the order it takes
    # them: only its projection has one, once the record can tell. None is "can't tell", never "none is up":
    # an updater from before the list, a phase before the bots are brought up, a record that does not say,
    # and a list in another form than this script knows. It refuses nothing: the list is an extra.
    bots = value.get("bots")
    if not isinstance(bots, list):
        return None
    for bot in bots:
        if (not isinstance(bot, dict) or set(bot) != {"fleet", "bot", "state"}
                or any(not isinstance(text, str) for text in bot.values())
                or not BOT_NAME.fullmatch(bot["fleet"]) or not BOT_NAME.fullmatch(bot["bot"])
                or bot["state"] not in BOT_STATES):
            return None
    return bots


def read_record(runner, env, python, found, confirm=False, bots=False):
    # The original record contract, also used by update and update-continue. With bots (update-status
    # asked with bots_version), the status also has the updater's list of bots, or None.
    for option in (("--browser-status",), ("--full",), ()):
        result = launch(runner, env, python, found, "status", *option, "--json")
        if not option or not unsupported_status_option(result, option[0]):
            break
    try:
        projected = option == ("--browser-status",)
        if result.returncode or projected and len(result.stdout) > MAX_BROWSER_STATUS:
            raise ValueError()
        value = json.loads(result.stdout, object_pairs_hook=unique)
        if not isinstance(value, dict) or value.get("read_only") is not True:
            raise ValueError()
        record = value["update"]
        if (isinstance(record, dict) and (projected or "health_errors" in record or record.get("phase") == "done")
                and not isinstance(record.get("health_errors"), dict)):
            raise ValueError()
        update = summary(record)
        if projected:
            units = value["units"]
            if units is not None and (update is None or update["phase"] not in UNIT_FIELDS
                    or not isinstance(units, dict) or set(units) != {"done", "total"}
                    or any(type(count) is not int for count in units.values())
                    or not 0 <= units["done"] <= units["total"] or units["total"] < 1):
                raise ValueError()
            if update is not None:
                update["units"] = units
        if bots and update is not None:
            # An updater that answers --full or less is older than the list, and no phase before the
            # restore has brought a bot up.
            update["bots"] = listed_bots(value) if projected and update["phase"] in {"restore", "done"} else None
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise Refusal("unavailable", "unavailable", "inspect", 6) from None
    if (confirm and projected and update is not None and update["phase"] == "done" and update["failed"]
            and not update["dispatched"] and not update["health_errors"] and runner.remaining() > 8):
        # A refused edit ends so, and the projection leaves mission_refused out: the
        # whole record, read briefly, says; a read that cannot say leaves it false.
        # At least 4 s stay for the rest of the answer.
        try:
            result = launch(runner, env, python, found, "status", "--full", "--json", timeout=4)
            whole = summary(json.loads(result.stdout, object_pairs_hook=unique)["update"])
            update["refused_edit"] = (not result.returncode and whole["request_id"] == update["request_id"]
                                      and whole["refused_edit"])
        except (ValueError, KeyError, TypeError, UnicodeError, Refusal):
            pass
    return update


# The updater owns the verdict. Admit only its display vocabulary and related
# evidence, never raw record fields or a new source of permission to act.
PROGRESS_KEYS = {
    "observed_at", "record_written_at", "attempt", "entry_seq", "phase", "maintenance", "kind",
    "state", "worker", "automatic", "next", "sustained", "prior_error", "entry_elapsed_s",
    "since_unit_s", "stage_inactive_s", "last_progress_at", "unhealthy_units", "wait", "units", "schedules",
}


def check_totals(view):
    units, schedules = view["units"], view["schedules"]
    if units is None and schedules is None:
        return
    if (not isinstance(units, dict) or set(units) != {"done", "total", "bots_done", "bots_total",
                                                      "other_done", "other_total"}
            or not isinstance(schedules, dict) or set(schedules) != {"held", "restored", "success_after_restore"}
            or schedules["success_after_restore"] is not None):
        raise ValueError()
    counted = view["phase"] in {"quiesce", "restore", "done"}
    for prefix in ("", "bots_", "other_"):
        done, total = units[prefix + "done"], units[prefix + "total"]
        if (not count(total) or counted != (done is not None)
                or counted and (not count(done) or done > total)):
            raise ValueError()
    if (units["total"] != units["bots_total"] + units["other_total"]
            or counted and units["done"] != units["bots_done"] + units["other_done"]
            or not count(schedules["held"]) or not count(schedules["restored"])
            or schedules["held"] + schedules["restored"] > (
                units["done"] if view["phase"] == "quiesce" else units["total"])):
        raise ValueError()
    if view["phase"] in {"restore", "done"} and (
            schedules["held"] > units["total"] - units["done"] or schedules["restored"] > units["done"]):
        raise ValueError()


def check_progress(view):
    if not isinstance(view, dict) or set(view) != PROGRESS_KEYS:
        raise ValueError()
    attempt, entry = view["attempt"], view["entry_seq"]
    phase, wait = view["phase"], view["wait"]
    if (phase not in PHASES or view["kind"] not in {"start", "first_team", "addition", "update"}
            or any(type(view[key]) is not bool for key in ("maintenance", "automatic", "sustained"))
            or phase != "commit" and view["maintenance"] != (phase in {"git", "environment", "publish", "migrate"})
            or view["prior_error"] is not None and type(view["prior_error"]) is not bool
            or attempt is not None and (not count(attempt) or attempt < 1)
            or entry is not None and (not count(entry) or attempt is None)
            or any(view[key] is not None and not count(view[key]) for key in (
                "entry_elapsed_s", "stage_inactive_s", "since_unit_s", "unhealthy_units"))):
        raise ValueError()
    for key in ("observed_at", "record_written_at", "last_progress_at"):
        stamp = view[key]
        if stamp is not None or key == "observed_at":
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp):
                raise ValueError()
            time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    check_totals(view)
    elapsed, inactive = view["entry_elapsed_s"], view["stage_inactive_s"]
    if ((elapsed is None) != (inactive is None)
            or elapsed is not None and inactive > elapsed
            or view["since_unit_s"] not in (None, inactive)
            or view["state"] in {"healthy", "interrupted"} and elapsed is None):
        raise ValueError()
    if (view["state"] == "waiting") != (wait is not None):
        raise ValueError()
    if wait is not None:
        phases = {"native_idle": {"quiesce"}, "drain": {"quiesce"},
                  "cutover": {"quiesce", "git", "environment", "publish", "commit"}}
        if (not isinstance(wait, dict) or set(wait) != {"reason", "seconds", "limit_s"}
                or phase not in phases[wait["reason"]] or not count(wait["seconds"])
                or inactive is None or wait["seconds"] > inactive
                or not count(wait["limit_s"]) or not wait["limit_s"]
                or view["automatic"] and wait["seconds"] >= wait["limit_s"]):
            raise ValueError()
    if not valid_advice(view):
        raise ValueError()


def valid_advice(view):
    state, worker, action = view["state"], view["worker"], view["next"]
    phase, entry = view["phase"], view["entry_seq"]
    if (worker != "unknown" and (phase == "prepare" or entry is None or view["units"] is None
                                 or view["prior_error"] is None)
            or state not in {"running", "waiting"} and (view["automatic"] or view["sustained"])
            or state not in {"healthy", "health_issues"} and view["unhealthy_units"] is not None):
        return False
    if state in {"running", "waiting"}:
        return (worker == "running" and entry and view["entry_elapsed_s"] is not None
                and view["stage_inactive_s"] is not None and (view["automatic"] or view["sustained"])
                and action == ("investigate" if view["sustained"] else "wait"))
    if state in {"starting", "resolving"}:
        return worker in {"starting", "running"} and action == "wait"
    if state == "unknown":
        return worker in {"unknown", "inactive", "failed"} and action == "inspect"
    if state == "healthy":
        return (worker == "inactive" and entry and phase == "done" and action == "verify_schedules"
                and view["unhealthy_units"] == 0 and view["units"]["done"] == view["units"]["total"])
    if state == "health_issues":
        errors = view["unhealthy_units"]
        return (worker in {"inactive", "failed"} and phase == "done" and action == "repair"
                and (entry != 0 or view["entry_elapsed_s"] is None)
                and view["units"]["done"] < view["units"]["total"]
                and (errors is None or 0 < errors <= view["units"]["total"] - view["units"]["done"]))
    if state in {"interrupted", "refused"} and action == "continue":
        return worker in {"inactive", "failed"} and phase != "done" and (entry or state == "refused")
    return (worker == "unknown" and view["attempt"] is None and (
        state == "setup" and view["kind"] != "update" and action == "return_to_setup"
        or state == "preparing" and phase == "prepare" and action == "inspect"
        or state == "awaiting_review" and phase == "quiesce" and action == "review"
        or state == "refused" and phase == "done" and action == "review"))


def read_browser_status(runner, env, python, found, expected):
    pin = ("--expected-request", expected["request_id"]) if expected else ()
    result = launch(runner, env, python, found, "status", "--browser-status-v2", *pin, "--json")
    try:
        # An updater predating both flags can parse the UUID as its optional
        # target or include it with the unknown options, depending on Python.
        option = "--browser-status-v2"
        if (unsupported_status_option(result, option)
                or pin and (unsupported_status_option(result, option + " --expected-request")
                            or unsupported_status_option(result, " ".join((option, *pin))))):
            if expected and "attempt" in expected:
                raise ValueError()  # No legacy read can confirm an entry.
            record = read_record(runner, env, python, found)
            binding = None if record is None else {key: record[key] for key in ("request_id", "target")}
            progress = None if record is None else {
                **{key: record[key] for key in ("kind", "phase", "maintenance", "units")},
                "state": "unknown", "worker": "unknown", "automatic": False, "next": "inspect"}
            value = {"browser_status_version": 1, "read_only": True, "binding": binding, "progress": progress}
        else:
            line = result.stdout
            if result.returncode or len(line) > MAX_BROWSER_STATUS or line.count(b"\n") != 1 or not line.endswith(b"\n"):
                raise ValueError()
            value = json.loads(line.decode("ascii"), object_pairs_hook=unique)
            if (not isinstance(value, dict) or set(value) != {"browser_status_version", "read_only", "binding", "progress"}
                    or type(value["browser_status_version"]) is not int or value["browser_status_version"] != 2
                    or value["read_only"] is not True):
                raise ValueError()
            binding, progress = value["binding"], value["progress"]
            if binding is not None or progress is not None:
                if not update_binding(binding) or set(binding) != {"request_id", "target"}:
                    raise ValueError()
                check_progress(progress)
        if expected and (binding is None or any(expected[key] != binding[key] for key in binding)
                         or "attempt" in expected and any(expected[key] != progress[key] for key in ("attempt", "entry_seq"))):
            raise ValueError()
        return value
    except (ValueError, KeyError, TypeError, RecursionError):
        raise unavailable("unavailable") from None


# What update-status names, asked with detail_version, where it otherwise answers unavailable.
# A lock or a part-written pack in the checkout is source_locked: git at work, or cut off.
FAULTS = {"existing_installation": "unknown_content", **{code: code for code in (
    "identity_changed", "source_mismatch", "account_changed", "unsupported_platform", "prerequisite_missing",
    "prerequisite_unusable")}}


def cut_off(value, ref, deadline):
    # An unfinished preparation, by the checks the next prepare makes itself: only what
    # passes them can go on. Without a receipt any revision can, so any stands in here.
    try:
        state = execute("status", {"expected_uid": value["expected_uid"], "source_revision": ref or "0" * 40}, deadline)[0]
    except Refusal as error:
        if error.code == "preparation_refused":  # a part is missing or not what it was
            error.fault = "identity_changed"
        raise
    if state not in {"incomplete", "absent"}:  # finished in the meantime
        raise unavailable("unavailable")
    answer = {**unrecorded(value, "incomplete"), "recorded_revision": ref}
    if ref and "compare_revision" in value:
        answer["relation"] = "same" if ref == value["compare_revision"] else "other"
    return answer


def left_off(update, data):
    # Whether a start or an update was written down and nobody is handing it over: the
    # updater holds its lock from the one to the other. None: this read cannot tell.
    if not unfinished(update) or update["dispatched"] or undispatched_team(update):
        return False
    try:
        lock = os.open(data / "state/update.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(lock)


def ancestor(runner, env, source, older, newer):
    return git(runner, env, source, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def dispatched(result, request_id=None, target=None):
    try:
        update = summary(json.loads(result.stdout, object_pairs_hook=unique)["update"])
    except (ValueError, TypeError, KeyError, UnicodeError):
        update = None
    if (result.returncode or update is None or request_id is not None and update["request_id"] != request_id
            or target is not None and update["target"] != target):
        return None
    return {"state": "updating", "request_id": update["request_id"], "target": update["target"]}


# update-status's ingress read: whether the system tailscaled already serves exactly
# the route the root ingress card (linux-system-v1.sh, kind ingress) would publish
# for this account, so a client can leave out a card that would change nothing.
# That script runs as root from a root-only store and this one cannot read or
# import it, so its predicate is copied below byte for byte; tests hold the copy to
# the original and run both on the same cases. The read writes nothing and never
# refuses: anything it cannot read answers unknown.
TAILSCALE_SOCKET = "/var/run/tailscale/tailscaled.sock"  # linux-system-v1.sh SOCKET
LOCAL_API_LIMIT = 262144  # linux-system-v1.sh LIMIT
DNS_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,240}[a-z0-9])?\.ts\.net")  # linux-system-v1.sh binding
# The longest the read takes, and it ends 5 s before the action's own budget.
INGRESS_SECONDS = 4

# The Tailscale releases the root card admits: claudlobby/plane/native_versions.py,
# the one source, embedded here by pack_linux_system.py (never edited by hand; a
# test holds it to that file). It runs in a namespace of its own, like the predicate.
_NATIVE_VERSIONS_SOURCE = r'''
# BEGIN PLANE NATIVE VERSIONS
"""Which official Tailscale releases setup admits: the one source of truth.

An official build reports its version (LocalAPI status `Version`) as
<major>.<minor>.<patch>-t<hash>-g<hash>. A stable build made from a
release-branch commit that has no patch tag yet also carries one change count,
<major>.<minor>.<patch>-<count>-t<hash>-g<hash>. The count is never part of the
release found or of the comparison with MINIMUM. Setup admits a well-formed
official stamp at or above MINIMUM, the oldest release qualified against what
setup reads and writes (LocalAPI status, profiles/current, and serve-config with
its ETag). The stamp is a compatibility gate, not proof of the daemon: its
identity, the LocalAPI allow-list, the answer shapes and the serve-config ETag
compare-and-set are checked separately and fail closed with their own codes. A
weekly CI canary (.github/workflows/tailscale-canary.yml) installs the newest
stable release and checks it through these readers against the real daemon.
Unstable-track builds (an odd minor) at or above MINIMUM are admitted on
purpose: they carry the same official stamp and pass the same daemon checks.
The canary qualifies stable releases only.

Three readers carry these exact bytes, so the file imports only re: the sealed
root SYSTEM artifact (pack_linux_system.py seals it as its own module), the
installed workspace entry preflight, and host-install-v1.sh, which embeds it
between fixed markers (pack_linux_system.py refreshes that block and a test
holds it to this file).
"""
import re

MINIMUM = (1, 104, 7)
_PART = r"(0|[1-9][0-9]{0,3})"
_COUNT = r"(?:-[1-9][0-9]{0,3})?"
_STAMP = re.compile(_PART + r"\." + _PART + r"\." + _PART + _COUNT + r"-t[0-9a-f]{9,40}-g[0-9a-f]{9,40}")


def release(stamp):
    """(major, minor, patch) of a well-formed official build stamp, else None."""
    if type(stamp) is not str:
        return None
    match = _STAMP.fullmatch(stamp)
    return tuple(int(part) for part in match.groups()) if match else None


def qualified(stamp):
    """True only for a well-formed official build stamp at or above MINIMUM."""
    found = release(stamp)
    return found is not None and found >= MINIMUM


def refusal(stamp):
    """The validated tokens a native_version_unqualified answer carries: the
    release found (or unrecognized, for anything not an official stamp) and the
    minimum. Neither ever repeats the daemon's own text."""
    found = release(stamp)
    return {"found": "unrecognized" if found is None else ".".join(str(part) for part in found),
            "minimum": ".".join(str(part) for part in MINIMUM)}
# END PLANE NATIVE VERSIONS
'''


def _native_versions():
    namespace = {"__name__": "_claudlobby_fixed_native_versions"}
    exec(compile(_NATIVE_VERSIONS_SOURCE, "<plane native versions>", "exec"), namespace)
    return namespace


_SERVE_PREDICATE_SOURCE = r'''
# BEGIN LINUX SYSTEM SERVE PREDICATE
import json
import re


class Refusal(Exception):
    def __init__(self, code):
        self.code = code


def require(ok, code):
    if not ok:
        raise Refusal(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def unique(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, "duplicate_field")
        out[key] = value
    return out


def decode(raw):
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        raise Refusal("invalid_json") from None


def closed_map(value, allowed):
    require(type(value) is dict and set(value) <= allowed, "unknown_serve_schema")


def serve_schema(value, service=False):
    closed_map(value, {"TCP", "Web", "Tun"} if service else {"TCP", "Web", "Services", "AllowFunnel", "Foreground"})
    for key in ("TCP", "Web", "Services", "AllowFunnel", "Foreground"):
        if key in value:
            require(value[key] is None or type(value[key]) is dict, "unknown_serve_schema")
    for port, handler in (value.get("TCP") or {}).items():
        require(re.fullmatch(r"[1-9][0-9]{0,4}", port) and int(port) < 65536, "unknown_serve_schema")
        closed_map(handler, {"HTTPS", "HTTP", "TCPForward", "TerminateTLS", "ProxyProtocol"})
        require(all(type(v) is bool for k, v in handler.items() if k in ("HTTPS", "HTTP"))
                and all(type(v) is str for k, v in handler.items() if k in ("TCPForward", "TerminateTLS"))
                and ("ProxyProtocol" not in handler or type(handler["ProxyProtocol"]) is int), "unknown_serve_schema")
    for host, web in (value.get("Web") or {}).items():
        require(type(host) is str and re.fullmatch(r"[A-Za-z0-9.-]+:[1-9][0-9]{0,4}", host), "unknown_serve_schema")
        closed_map(web, {"Handlers"}); require(type(web.get("Handlers")) is dict, "unknown_serve_schema")
        for mount, handler in web["Handlers"].items():
            require(type(mount) is str and mount.startswith("/"), "unknown_serve_schema")
            closed_map(handler, {"Path", "Proxy", "Text", "AcceptAppCaps", "Redirect"})
            require(all(type(v) is str for k, v in handler.items() if k != "AcceptAppCaps")
                    and ("AcceptAppCaps" not in handler or type(handler["AcceptAppCaps"]) is list
                    and all(type(x) is str for x in handler["AcceptAppCaps"])), "unknown_serve_schema")
    for config in (value.get("Services") or {}).values():
        serve_schema(config, True)
    for enabled in (value.get("AllowFunnel") or {}).values():
        require(type(enabled) is bool, "unknown_serve_schema")
    require(not value.get("Foreground"), "foreground_serve_refused")
    if "Tun" in value:
        require(type(value["Tun"]) is bool, "unknown_serve_schema")


def ingress_after(old, dns, home, uid):
    value = {} if old is None else decode(canonical(old)); serve_schema(value)
    target = dns + ":443"
    require(type(uid) is int and uid > 0, "invalid_request")
    require(not (value.get("AllowFunnel") or {}).get(target), "target_funnel_refused")
    desired_tcp = {"HTTPS": True}
    desired_web = {"Handlers": {"/": {"Proxy": "unix:/run/claudlobby-owner-" + str(uid) + ".sock"}}}
    prior_web = {"Handlers": {"/": {"Proxy": "unix:" + home + "/.local/share/claudlobby-browser/data/state/owner/owner.sock"}}}
    tcp = value.get("TCP") or {}; web = value.get("Web") or {}
    require("443" not in tcp or tcp["443"] == desired_tcp, "occupied_443")
    require(all(not key.endswith(":443") or key == target and entry in (desired_web, prior_web) for key, entry in web.items()), "occupied_443")
    value["TCP"] = dict(tcp); value["TCP"]["443"] = desired_tcp
    value["Web"] = dict(web); value["Web"][target] = desired_web
    return value
# END LINUX SYSTEM SERVE PREDICATE
'''


def _serve_predicate():
    """The root card's own predicate, in a namespace of its own, never installed code."""
    namespace = {"__name__": "_claudlobby_fixed_serve_predicate"}
    exec(compile(_SERVE_PREDICATE_SOURCE, "<linux-system serve predicate>", "exec"), namespace)
    return namespace


def _root_folders(path):
    # Each folder above the socket is root's and no one else can write it.
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise OSError("untrusted socket folder")


def _native_socket():
    # The system daemon's socket, as the root card admits it: a root-owned socket
    # under root-owned folders that no one else can write.
    path = Path(TAILSCALE_SOCKET).resolve(strict=True)
    _root_folders(path)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
        raise OSError("untrusted socket")
    return path


def _root_daemon(connection):
    # The peer is a daemon run by root, as the root card checks it. An ordinary
    # account cannot read a root process's executable, so that is not checked here.
    import socket
    import struct
    pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != 0 or pid <= 1:
        raise OSError("not the root daemon")


def tailscale_get(endpoint, end):
    """One GET from the system tailscaled's local API, sent as the root card sends it:
    its bytes, at most LOCAL_API_LIMIT. Every wait ends by `end`."""
    import http.client
    import socket
    if endpoint not in {"status", "serve-config"}:
        raise ValueError(endpoint)
    def left():
        value = end - time.monotonic()
        if value <= 0:
            raise TimeoutError()
        return value
    class Bounded(socket.socket):
        def recv_into(self, *arguments):
            self.settimeout(left())
            return super().recv_into(*arguments)
    path = _native_socket()
    connection = Bounded(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(left())
        connection.connect(str(path))
        _root_daemon(connection)
        client = http.client.HTTPConnection("local-tailscaled.sock", timeout=left())
        client.sock = connection
        connection.settimeout(left())
        client.request("GET", "/localapi/v0/" + endpoint,
                       headers={"Host": "local-tailscaled.sock", "Content-Type": "application/json"})
        response = client.getresponse()
        raw = response.read(LOCAL_API_LIMIT + 1)
        if response.status != 200 or len(raw) > LOCAL_API_LIMIT:
            raise OSError("local API answer refused")
        return raw
    finally:
        connection.close()


def in_the_way(code, serve, target, home, uid):
    """What the root card would refuse to replace on port 443, from what Serve holds."""
    if code == "target_funnel_refused":
        return "funnel"
    if code not in {"occupied_443", "foreground_serve_refused"}:
        return None
    routes = {key: entry for key, entry in (serve.get("Web") or {}).items() if key.endswith(":443")}
    found = {handler.get("Proxy") or "" for entry in routes.values()
             for handler in (entry.get("Handlers") or {}).values()}
    plain = (serve.get("TCP") or {}).get("443") in (None, {"HTTPS": True})
    legacy = "/.local/share/claudlobby-browser/data/state/owner/owner.sock"
    if code == "occupied_443" and plain and found and all(
            re.fullmatch(r"unix:/run/claudlobby-owner-[0-9]+\.sock", route)
            or route.startswith("unix:/") and route.endswith(legacy) for route in found):
        mine = {"unix:/run/claudlobby-owner-" + str(uid) + ".sock", "unix:" + home + legacy}
        if not found <= mine:
            return "another_account"
        if routes.keys() - {target}:
            return "older_address"
    return "another_program"


def ingress(node_key, home, uid, deadline, way=None):
    """exact: Serve already holds exactly the route the root card would set for this
    account, on the node named, with the daemon as that card requires it; differs: a
    fact read is otherwise, or the card would refuse what Serve holds; unknown:
    something could not be read, and always off Linux. Never refuses, never writes.
    exact says only that the card could not change Serve, not that it would succeed:
    the card also checks what this read does not or cannot (the daemon's executable,
    the current profile, the configuration's ETag, operations pending in its store,
    the account's shell, the shape of its home, and whether the owner relay is in place).
    way: a list that gets, beside differs, what is in the way when that is known."""
    way = [] if way is None else way
    end = min(time.monotonic() + INGRESS_SECONDS, deadline - 5)
    try:
        if platform.system() != "Linux":
            return "unknown"
        predicate, versions = _serve_predicate(), _native_versions()
        def read(endpoint):
            raw = tailscale_get(endpoint, end)
            return predicate["decode"](raw) if raw else None
        status = read("status")
        own = status.get("Self") if isinstance(status, dict) else None
        if not isinstance(own, dict):
            return "unknown"
        state, tun, version = status.get("BackendState"), status.get("TUN"), status.get("Version")
        key, name, domains = own.get("PublicKey"), own.get("DNSName"), status.get("CertDomains")
        if (not all(isinstance(item, str) for item in (state, version, key, name)) or type(tun) is not bool
                or domains is not None and not isinstance(domains, list)):
            return "unknown"
        dns = name.rstrip(".")
        # Any release the card admits reads alike, so an automatic Tailscale update
        # at or above the minimum leaves an exact route exact.
        if (state != "Running" or tun is not True or not versions["qualified"](version) or key != node_key
                or not DNS_NAME.fullmatch(dns) or dns not in (domains or [])):
            way.append("tailscale")
            return "differs"
        before = read("serve-config")
        try:
            after = predicate["ingress_after"](before, dns, str(home), uid)
        except predicate["Refusal"] as error:
            way.append(in_the_way(error.code, before, dns + ":443", str(home), uid))
            return "differs"
        return "exact" if before == after else "differs"
    except Refusal:
        # Only the action's own signal handler raises this here: SIGTERM, SIGINT, or
        # its budget alarm, which the read's own end keeps clear of. Each ends the
        # action as it does anywhere else.
        raise
    except Exception:
        return "unknown"


# update-status's system read: the root system card (linux-system-v1.sh, kind system)
# writes SETTLED/<uid>.json only when a system request completed for that account, and
# removes it when the next one is admitted. Root is the authority; this read only checks
# that the note is root's and names this account, node and leaf.
SETTLED = "/var/lib/claudlobby-browser-system-settled"  # linux-system-v1.sh SETTLED
SETTLED_OWNER = 0
SETTLED_GROUP = 0
RELAY_RUN = "/run"  # linux-system-v1.sh RELAY_RUN: the relay socket is /run/claudlobby-owner-<uid>.sock
SETTLED_LIMIT = 4096
# The words update-status answers for system and ingress, in one place: the
# website's decoder is held to these.
SYSTEM_WORDS = ("settled", "optional", "unsettled")
INGRESS_WORDS = ("exact", "differs", "unknown")

# The System tools ledger: claudlobby/preinstall/linux_system_ledger.py, the one
# source, embedded here by pack_linux_system.py (never edited by hand; a test holds
# it to that file): the earlier leaves whose completed card is enough for this
# revision. It runs in a namespace of its own, like the predicate.
_LINUX_SYSTEM_LEDGER_SOURCE = r'''
# BEGIN LINUX SYSTEM LEDGER
"""Earlier System tools leaves whose completed card already leaves what this revision
of Claudlobby needs from root. pack_linux_system.py writes it and copies it into
host-install-v1.sh; never part of the leaf, which it names. LEAF is sha256 of
linux-system-v1.sh; CONTRACT fingerprints what the card leaves that this revision
relies on; SUFFICIENT maps each earlier leaf, newest first, to (its CONTRACT, why
the change to the next newer leaf is optional). A changed CONTRACT empties it."""
LEAF = "847009cedd84dd46cfd7f8fa9e7b881cafaa1e05747a3dd803a67346a4aadcac"
CONTRACT = "77ab04377e3234a6460f3814cb2d94af3dd86e3934b8279e9914f1539e279cad"
SUFFICIENT = {}
# END LINUX SYSTEM LEDGER
'''


def _ledger():
    namespace = {"__name__": "_claudlobby_fixed_linux_system_ledger"}
    exec(compile(_LINUX_SYSTEM_LEDGER_SOURCE, "<linux system ledger>", "exec"), namespace)
    return namespace


def system_settled(leaf, node_key, home, uid):
    """settled: root's note says the system card with exactly these bytes (`leaf`)
    completed for this account (uid, name and home) on this node, and the relay's
    socket is in place now, root's with group 0 and mode 0600; optional: the same,
    except that the note names an earlier leaf this script's ledger lists as enough
    for this revision and `leaf` is the ledger's own (running the card would change
    something, but nothing this revision needs); unsettled for anything else,
    anything that cannot be read, and always off Linux. Never refuses, never writes.
    A note is root's verification when it completed, not a fresh inspection."""
    try:
        if platform.system() != "Linux":
            return "unsettled"
        path = Path(SETTLED) / (str(uid) + ".json")
        _root_folders(path)
        value = json.loads(plain_file(path, SETTLED_LIMIT, mode=0o644, owner=SETTLED_OWNER), object_pairs_hook=unique)
        expected = {"schema_version": 1, "kind": "system", "account": pwd.getpwuid(uid).pw_name,
                    "uid": uid, "home": str(home), "node_key": node_key}
        if (not isinstance(value, dict) or set(value) != {*expected, "artifact_sha256", "request_id", "completed_at"}
                or any(type(value[key]) is not type(item) or value[key] != item for key, item in expected.items())
                or type(value["artifact_sha256"]) is not str):
            return "unsettled"
        relay = Path(RELAY_RUN) / ("claudlobby-owner-" + str(uid) + ".sock")
        _root_folders(relay)
        info = relay.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != SETTLED_OWNER or info.st_gid != SETTLED_GROUP
                or stat.S_IMODE(info.st_mode) != 0o600):
            return "unsettled"
        if value["artifact_sha256"] == leaf:
            return "settled"
        ledger = _ledger()
        if leaf == ledger["LEAF"] and value["artifact_sha256"] in ledger["SUFFICIENT"]:
            return "optional"
        return "unsettled"
    except Refusal as error:
        if error.code == "existing_installation":  # plain_file's refusal of the note: not root's
            return "unsettled"
        raise  # the action's own signals and budget alarm
    except Exception:
        return "unsettled"


def unrecorded(value, state, status_key="update", fault=None):
    # An answer without a finished preparation: everything about one is null.
    return {"state": state, "recorded_revision": None, "installed_revision": None, "receipt_is_ancestor": None,
            "binding_sha256": None, "setup": None, "interpreter": None, status_key: None,
            **({"relation": None} if "compare_revision" in value else {}),
            **({"fault": fault, "left_off": None} if "detail_version" in value else {}),
            **({"closed": None} if "closed_version" in value else {})}


def update_execute(action, value, deadline):
    runner, detail, closed = Runner(deadline), "detail_version" in value, "closed_version" in value
    try:
        try:
            home = account_profile(value["expected_uid"])
            if detail:
                directory(home / ".local"), directory(home / ".local/share")
        except Refusal as error:
            if error.code == "existing_installation":
                error.fault = "home_folders"
            raise
        python = independent_python()
        foreign = shutil.which("claudlobby", path=os.environ.get("PATH", ""))
        family = home / ".local/share/claudlobby-browser"
        if foreign and Path(foreign) != family / "install/bin/claudlobby":
            raise Refusal("foreign_cli")
        reads, env = fixed_environment(home), update_environment(home)
        def native(answer):
            if "system_leaf_sha256" in value:
                # Local files only; at most 21 bytes more (,"system":"unsettled").
                answer["system"] = system_settled(value["system_leaf_sha256"], value["ingress_node_key"], home,
                                                  value["expected_uid"])
            if "ingress_node_key" in value:
                # Last: everything above is read before this read's own time starts.
                # At most 20 bytes more (,"ingress":"differs"): an answer already
                # within 41 bytes of 8192 (with system) answers unavailable, as any longer one does.
                # detail_version adds at most 80 more, and closed_version at most 200.
                # bots_version adds 12 (,"bots":null) or, in their place, 8 and its list. The list takes only
                # the room that the rest of the answer leaves of 8192: update_main answers null for one that
                # does not fit, so the list itself never makes an answer unavailable.
                way = []
                answer["ingress"] = ingress(value["ingress_node_key"], home, value["expected_uid"], deadline,
                                            *([way] if detail else []))
                if detail:
                    answer["ingress_in_way"] = way[0] if way else None
            return answer
        modern = action == "update-status" and "browser_status_version" in value
        status_key = "browser_status" if modern else "update"
        try:
            found = installed(home, python, runner, reads)
        except Refusal as error:
            if not detail or error.code != "not_prepared":
                raise
            return native(cut_off(value, error.ref, deadline))
        except FileNotFoundError:
            raise Refusal("identity_changed") from None
        if found is None:
            if action != "update-status":
                raise Refusal("not_prepared")
            if "expected_update" in value:
                raise unavailable("unavailable")
            return native(unrecorded(value, "absent", status_key))
        head, source = found["head"], found["source"]
        if action == "update-status":
            bots = "bots_version" in value
            status = (read_browser_status(runner, env, python, found, value.get("expected_update"))
                      if modern else read_record(runner, env, python, found, confirm=True, bots=bots))
            left = None
            if detail:
                left = left_off(status, found["data"])
                if left and runner.remaining() < 8:
                    left = None  # a slow computer: this read must not cost the whole answer
                elif left:
                    # It may have been handed over between that read and the free lock: read it once more.
                    status = read_record(runner, env, python, found, confirm=True, bots=bots)
                    left = left_off(status, found["data"])
            answer = {"state": "recorded", "recorded_revision": found["receipt"]["ref"], "installed_revision": head,
                      "receipt_is_ancestor": ancestor(runner, reads, source, found["receipt"]["ref"], head),
                      "binding_sha256": found["binding"], "setup": found["setup"],
                      "interpreter": found["interpreter"], status_key: status,
                      **({"fault": None, "left_off": left} if detail else {}),
                      **({"closed": closed_since(closed_notes(found["data"]), status)} if closed else {})}
            if "compare_revision" in value:
                compare = value["compare_revision"]
                answer["relation"] = ("same" if compare == head else "ahead"
                                      if ancestor(runner, reads, source, compare, head) else "other")
            return native(answer)
        update = read_record(runner, env, python, found)
        if action == "update":
            target = value["target_revision"]
            code = update_refusal(update, head, value["expected_installed_revision"], target,
                                  found["setup"] == "started")
            if code:
                raise Refusal(code)
            before = closed_notes(found["data"]) if closed else {}
            result = launch(runner, env, python, found, "apply", target, timeout=BUDGETS[action])
            answer = dispatched(result, target=target)
            if answer is not None:
                return answer
            if result.returncode == EDITS_PENDING_EXIT:
                # Before closed: the same call can have closed an older update first.
                raise Refusal("edits_pending")
            after = closed_notes(found["data"]) if closed else {}
            if after.keys() - before.keys():
                # Only what update-status then names too. It names none while an update is unfinished, such as
                # one whose closing stopped part way, or a new one to this commit that an older one was closed for.
                told = closed_since(after, read_record(runner, env, python, found))
                if told and told["request_id"] not in before and told["target"] == target:
                    raise Refusal("closed")
            if result.returncode == NOT_CONTINUABLE_EXIT:
                # A team preparation for this target appeared after the read above.
                raise Refusal("update_in_progress")
            # The updater refuses anything but a fast-forward to a commit it fetched.
            if (git(runner, reads, source, "cat-file", "-e", target + "^{commit}", check=False).returncode == 0
                    and not ancestor(runner, reads, source, head, target)):
                raise Refusal("not_forward")
            raise Refusal("unavailable", "unavailable", "inspect", 6)
        request_id = value["request_id"]

        def another():
            # Another update is on record, or none: was this one closed?
            return Refusal("closed" if closed and request_id in closed_notes(found["data"]) else "no_such_request")
        code = continue_refusal(update, request_id)
        if code:
            raise another() if code == "no_such_request" else Refusal(code)
        result = launch(runner, env, python, found, "continue", "--expected-request", request_id, timeout=BUDGETS[action])
        answer = dispatched(result, request_id=request_id)
        if answer is not None:
            return answer
        if result.returncode == NOT_CONTINUABLE_EXIT:
            raise Refusal("not_continuable")
        if continue_refusal(read_record(runner, env, python, found), request_id) == "no_such_request":
            raise another()
        raise Refusal("unavailable", "unavailable", "inspect", 6)
    except Refusal as error:
        if not detail:
            raise
        if error.code == "preparation_in_progress":
            return unrecorded(value, "busy")
        fault = error.fault or FAULTS.get(error.code)
        if fault is None:
            raise
        return unrecorded(value, "blocked", fault=fault)
    except Exception:
        raise Refusal("unavailable", "unavailable", "inspect", 6) from None
    finally:
        runner.close()


def update_main(action, fd=0):
    # update-status reads; update and update-continue have the updater already on
    # this computer move it, dispatch and exit. None waits for the updater,
    # rewrites the receipt or asks anything.
    os.umask(0o077)
    start = action in START_AGAIN_ACTIONS
    operation = START_AGAIN_ACTIONS[action] if start else UPDATE_ACTIONS[action]
    deadline = STARTED + BUDGETS[action]
    exit_code = 0
    def interrupted(_number, _frame):
        raise Refusal("unavailable", "unavailable", "inspect", 6)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGALRM, interrupted)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline - time.monotonic() - 4))
    try:
        answer = (start_again_execute if start else update_execute)(action, request(fd, deadline, action), deadline)
    except Refusal as error:
        if error.code == "invalid_request":
            answer, exit_code = {"state": "refused", "code": "invalid_request"}, 2
        elif error.state == "refused" and error.code == "foreign_cli":
            # Managed-path ambiguity (including a Git lock) remains unavailable.
            answer, exit_code = {"state": "refused", "code": "existing_installation"}, 4
        elif error.state == "refused" and error.code in (START_AGAIN_REFUSALS if start else UPDATE_REFUSALS[action]):
            answer, exit_code = {"state": "refused", "code": error.code}, 4
        elif start and (error.state, error.code) == ("busy", "preparation_in_progress"):
            answer, exit_code = {"state": "busy", "code": error.code}, 4
        else:
            answer, exit_code = {"state": "unavailable", "code": "unavailable"}, 6
    except Exception:
        answer, exit_code = {"state": "unavailable", "code": "unavailable"}, 6
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    def line():
        return (json.dumps({"schema_version": 1, "operation": operation, **answer}, sort_keys=True,
                           separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    output, update = line(), answer.get("update")
    if len(output) > 8192 and isinstance(update, dict) and update.get("bots") is not None:
        # Asked with bots_version: an answer with no room for the list of bots says "can't tell" there.
        update["bots"] = None
        output = line()
    if len(output) > 8192:
        output, exit_code = (json.dumps({"schema_version": 1, "operation": operation, "state": "unavailable",
                                         "code": "unavailable"}, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"), 6
    sys.stdout.buffer.write(output)
    return exit_code


# Start again: see the owner SSH carrier document. Checks and removal run under the locks, held
# through the last rename. start-again-status holds the preparation lock shared and probes each
# other lock shared for an instant, so it cannot see a running launcher's shared hold.
START_AGAIN_ACTIONS = {"start-again-status": "host-start-again-status-v1", "start-again": "host-start-again-v1"}
# A held preparation lock answers busy (preparation_in_progress); any other failure is unavailable.
START_AGAIN_REFUSALS = {"account_changed", "already_current", "identity_changed", "started", "in_use",
                        "unknown_content", "team_files", "first_team_not_empty"}
# Moved into family/start-again in this order, install last: while install/ is in place the
# computer still reads as prepared, and a run that stopped part way is finished by the next.
START_AGAIN_ORDER = ("data", "staging", "provider-profile", "provider-bin", "host-policy", "install")
UNIT_NAME = re.compile(r"(claudlobby-|com\.claudlobby\.update\.)[A-Za-z0-9_.@-]+\.(service|timer)")
SIGNIN_LINE = re.compile(rb"(export )?CLAUDE_CODE_OAUTH_TOKEN=.*")
# What each folder may hold. A name maps to "f" (a regular file), "e" (the settings file, holding
# nothing but the Claude sign-in that setup saves there), "s" (a socket), "t" (an owned
# tree: only its kinds of entry, owner and device are checked), "r" (the same for a folder that
# services write in: sockets too, and an entry may go while it is looked at) or another layout (a
# private directory). A pattern is a crash leftover or a name that carries an id.
LAYOUT = {
    "install": ({"preparation.lock": "f", "preparation.json": "f", "installation.json": "f", "src": "t",
                 "env": "t", "bin": "bin", "cache": "cache"}, ((r"\.update-.+", "f"), (r"\.installation-.+", "f"))),
    "bin": ({"claudlobby": "f", "claudlobby-update": "f"},  # the job only of a start whose record names it
            ((r"\.launcher-.+", "f"), (r"com\.claudlobby\.update\..+\.service", "f"),
             (r"\.update-job-.+", "f"))),
    "cache": ({"bootstrap-wheels": "wheels", "bootstrap-requirements.lock": "f"}, ((r"\.update-.+", "f"),)),
    "wheels": ({}, ((r".+\.whl", "f"),)),
    "data": ({".env": "e", ".env.lock": "f", "state": "state"}, ((r"\.env\.tmp-claudlobby-.+", "f"),)),
    "state": ({"runtime-use.lock": "f", "update.lock": "f", "setup-preview.lock": "f", "provider-signin.lock": "f",
               "host-uid": "f", "owner": "owner", "plane": "plane", "provider-signin": "signin",
               "update.json": "f", "update-work": "t"},  # only a start's that was never handed over
              ((r"\.host-uid\..+\.tmp", "f"), (r"\.update-.+", "f"))),
    # data/ of a start that was handed over: its services write in state/ and runtime/.
    "ran": ({".env": "e", ".env.lock": "f", "state": "r", "runtime": "r"}, ((r"\.env\.tmp-claudlobby-.+", "f"),)),
    "owner": ({"owner.sock": "s", "owner.sock.lock": "f", "owner.sock.guide": "f", "owner.sock.guide-stop": "f"}, ()),
    "plane": ({"owner-access.db": "f", "owner-access.db-wal": "f", "owner-access.db-shm": "f",
               "owner-access.db-journal": "f"}, ((r"\.owner-access-.+", "f"),)),
    "signin": ({}, ((r"claude-signin-" + UUID.pattern, "attempt"),)),
    "attempt": ({"claude": "f"}, ()),
    "host-policy": ({"system.yaml": "f"}, ((r"\.owner-policy-.+", "f"),)),
    "provider-bin": ({"claude": "f"}, ((r"\.claude-stage-.+", "f"),)),
}
COMPONENTS = {"install": "install", "data": "data", "staging": "t", "host-policy": "host-policy",
              "provider-bin": "provider-bin", "provider-profile": "t"}
# What the computer's own start writes in data/state: no sign of a start while _own_start knows its record.
START_WRITTEN = {"update.json", "update-work"}
# Any of these, or data/runtime, means a team was started: refused as `started`, before anything is removed.
STARTED_STATE = {"config.json", "selected-release.json", "migrations", "activations", "update.json",
                 "update-work", "releases", "config-plans"}
STARTED_STATE_PREFIXES = ("restored-backup", "setup-finish-")
STARTED_UPDATER_JOB = "com.claudlobby.update."
LINUX_UNIT_SUFFIXES = (".service", ".timer", ".socket", ".path", ".target", ".mount", ".slice")
# The locks held after install/preparation.lock, relative to data/, when the file exists.
START_AGAIN_LOCKS = ("state/runtime-use.lock", "state/update.lock", "state/owner/owner.sock.lock",
                     "state/setup-preview.lock", "state/provider-signin.lock", "state/owner/owner.sock.guide",
                     ".env.lock")
# Services of a start may hold these while they work, so they are taken once those are stopped.
SERVICE_LOCKS = ("state/runtime-use.lock", "state/owner/owner.sock.lock")


def _listing(path):
    # Names in a real directory; a link or a file lists nothing, and the content check refuses it.
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            return []
    except (FileNotFoundError, NotADirectoryError):
        return []
    return os.listdir(path)


def _take(path, exclusive, preparation=False):
    # lock_open with its size rule off: owner.sock.lock and provider-signin.lock hold bytes.
    try:
        return lock_open(path, False, exclusive, True)
    except FileNotFoundError:
        return None
    except Refusal as error:
        if error.code == "preparation_in_progress":
            raise error if preparation else Refusal("in_use") from None
        raise Refusal("unknown_content") from None
    except OSError:
        raise Refusal("unknown_content") from None


def _lock_folder(path, exclusive):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise Refusal("preparation_in_progress", "busy", "inspect") from None
    return descriptor


def _member(path, kind, device):
    info = path.lstat()
    shape = stat.S_IFMT(info.st_mode)
    if info.st_uid != os.geteuid() or info.st_dev != device:
        raise Refusal("unknown_content")
    if kind in ("f", "e", "s"):
        if shape != (stat.S_IFSOCK if kind == "s" else stat.S_IFREG):
            raise Refusal("unknown_content")
        if kind == "e" and any(line.strip() and not SIGNIN_LINE.fullmatch(line)
                               for line in plain_file(path, 65536, mode=None).splitlines()):
            raise Refusal("unknown_content")
        return
    if shape != stat.S_IFDIR or kind != "r" and stat.S_IMODE(info.st_mode) != 0o700:
        raise Refusal("unknown_content")
    if kind in ("t", "r"):
        _owned_tree(path, device, kind == "r")
    else:
        _layout(path, kind, device)


def _layout(path, name, device):
    names, patterns = LAYOUT[name]
    with os.scandir(path) as entries:
        for entry in list(entries):
            kind = names.get(entry.name)
            for pattern, found in patterns:
                if kind is None and re.fullmatch(pattern, entry.name):
                    kind = found
            if kind is None:
                raise Refusal("unknown_content")
            _member(Path(entry.path), kind, device)


def _owned_tree(root, device, live=False):
    # Only directories, files and links, all this account's, all on one device; a link is
    # looked at, never followed. A directory must let its owner list and change it. ``live``: see "r".
    kinds = (stat.S_IFREG, stat.S_IFLNK) + ((stat.S_IFSOCK,) if live else ())
    pending = [root]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                entries = list(entries)
        except FileNotFoundError:
            if live:
                continue
            raise
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                if live:
                    continue
                raise
            shape = stat.S_IFMT(info.st_mode)
            if info.st_uid != os.geteuid() or info.st_dev != device:
                raise Refusal("unknown_content")
            if shape == stat.S_IFDIR:
                if info.st_mode & 0o700 != 0o700:
                    raise Refusal("unknown_content")
                pending.append(entry.path)
            elif shape not in kinds:
                raise Refusal("unknown_content")


def _recorded_ref(install, pin):
    # Only the receipt's revision: finished and equal to the pin, there is nothing to start again.
    try:
        recorded = read_json(install / "preparation.json")
        ref = recorded.get("ref") if isinstance(recorded, dict) else None
        found = isinstance(ref, str) and SHA.fullmatch(ref)
    except (Refusal, OSError, UnicodeError):
        found = False
    if not found:
        raise Refusal("identity_changed")
    if ref == pin and recorded.get("complete") is not False:
        raise Refusal("already_current")
    return ref


def _owned_receipt(install, data, python, ref):
    # The receipt is this installer's own and the checkout is still at the commit it names. A
    # preparation that stopped before it finished (complete false) may lack or part-have both.
    try:
        state = receipt(install / "preparation.json", binding(install, data, ref, python))
        try:
            named = read_json(install / "installation.json", 4096)
        except FileNotFoundError:
            named = None
        # Written just after the receipt: an install that was cut off there has none yet.
        if named != {"schema": 1, "data_root": str(data)} and (named is not None or state["revision"] is not None):
            raise Refusal("identity_changed")
        try:
            head = plain_file(install / "src/.git/HEAD", 256, mode=None).decode("ascii").strip()
        except (FileNotFoundError, NotADirectoryError):
            head = None
        if head is None and state["complete"]:
            raise Refusal("identity_changed")
        if head is not None and (head != state["ref"] if state["complete"] or SHA.fullmatch(head) else False):
            raise Refusal("identity_changed")
        return state
    except (Refusal, OSError, UnicodeError):
        raise Refusal("identity_changed") from None


def _own_start(family, home, data):
    """What the record in ``data`` says of the computer's own start (no team in it), as the units it named: a
    dictionary of name to digest. Empty while it was only written down and prepared: nothing of it was installed
    then, and its folder comes first, so there may be no record at all. The updater's job is put in place just
    before the record names it, so then it is the one named here. None for anything else, which counts as
    started: another record, one that can't be read, a start that finished well."""
    try:
        record = json.loads(plain_file(data / "state/update.json", 16 * 1024 * 1024), object_pairs_hook=unique)
    except FileNotFoundError:
        return {}
    except (Refusal, OSError, ValueError, TypeError, RecursionError):
        return None
    units = home / ".config/systemd/user"
    try:
        scope, job = record["initialization_scope"], record.get("updater_job")
        if (not update_binding(record) or record["schema"] != 1 or record["installation"] != str(family / "install")
                or record["data_root"] != str(family / "data") or scope["manifests"] != []
                or any(record.get(key) is not None for key in ("addition_scope", "conversion_scope", "mission_edit"))
                or record["phase"] == "done" and not record.get("health_errors")):
            return None
        if job is None:
            early = (record.get("job_dispatch") is None and record["phase"] in ("prepare", "quiesce")
                     and record["maintenance"] is False and record["git_complete"] is False)
            if not early:
                return None
            name, digest = _updater_job(family / "install")
            there = platform.system() == "Linux" and any(
                os.path.lexists(folder / name) for folder in (family / "install/bin", units))
            return {name: digest} if there else {}
        named = [(job["installed"], job["sha256"])]
        for item in record["consumers"].values():
            named.append((item["intent"]["absence"]["destination"], item["intent"]["candidate"]["sha256"]))
        found = {Path(path).name: digest for path, digest in named}
        if (platform.system() != "Linux" or len(found) != len(named)
                or any(path != str(units / Path(path).name) or not UNIT_NAME.fullmatch(Path(path).name)
                       or not re.fullmatch(r"[0-9a-f]{64}", digest) for path, digest in named)):
            return None
        return found
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def _ran(start):
    # Its services were installed by the updater, and wrote in data/: the updater's job alone writes nothing there.
    return start is not None and len(start) > 1


def _job_may_come(data):
    # The updater's job was asked for and has not looked at the record yet: it can be queued, with no lock held and
    # nothing to see. team_start.py's team_state has the rule: a run that left an error came, and else only a restart
    # of the computer ends that.
    record = json.loads(plain_file(data / "state/update.json", 16 * 1024 * 1024))
    if record.get("job_outcome") or record.get("stage_error") or (record.get("job_dispatch") or {}).get("state") != "pending":
        return False
    asked = (record.get("job_clock") or {}).get("pending_at")
    up = time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))
    return type(asked) not in (int, float) or asked >= time.time() - up - 1


def _updater_job(install):
    # What update_job.py writes for a path that needs no quoting. Any other path only differs, which is refused.
    name = "com.claudlobby.update." + hashlib.sha256(str(install).encode()).hexdigest()[:16] + ".service"
    text = ("[Unit]\nDescription=Claudlobby independent update\n[Service]\nType=exec\n"
            f"WorkingDirectory={install}\nExecStart=\"{install}/bin/claudlobby-update\" \"_run\"\n"
            "Restart=no\nKillMode=control-group\nTimeoutStopSec=30\n")
    return name, hashlib.sha256(text.encode()).hexdigest()


def _named_file(path, digest):
    try:
        return hashlib.sha256(plain_file(path, 1024 * 1024, mode=None)).hexdigest() == digest
    except (Refusal, OSError):
        return False


def _started_check(family, home, start):
    data = family / "data"
    if start is None or not _ran(start) and "runtime" in _listing(data) or "bots" in _listing(data / "runtime"):
        raise Refusal("started")
    signs = STARTED_STATE - START_WRITTEN - ({"config.json"} if _ran(start) else set())
    for name in _listing(data / "state"):
        if name in signs or name.startswith(STARTED_STATE_PREFIXES):
            raise Refusal("started")
    if not _ran(start) and any(name.startswith("plane.db") for name in _listing(data / "state/plane")):
        raise Refusal("started")
    # Every unit here has to be one that the start named, with the content it wrote.
    units = home / ("Library/LaunchAgents" if platform.system() == "Darwin" else ".config/systemd/user")
    ours = [(family / "install/bin", name) for name in _listing(family / "install/bin") if name.startswith(STARTED_UPDATER_JOB)]
    ours += [(units, name) for name in _listing(units)
             if (name.startswith(("com.claudlobby.", "claudlobby-")) if platform.system() == "Darwin"
                 else name.startswith("claudlobby") or name.endswith(LINUX_UNIT_SUFFIXES))]
    if any(name not in start or not _named_file(folder / name, start[name]) for folder, name in ours):
        raise Refusal("started")
    # Teams somebody wrote, on a computer that shows no other sign of a start: theirs, never removed.
    if {"local", "fleet.yaml"} & set(_listing(data)):
        raise Refusal("team_files")


class _Units:
    """The units of a start that was handed over, through this account's own systemd."""
    def __init__(self, home, start, runner):
        self.folder, self.runner = home / ".config/systemd/user", runner
        self.names = sorted(start, key=lambda name: (not name.endswith(".timer"), name))  # a timer before its service
        self.start, self.env = start, update_environment(home)

    def call(self, *arguments):
        result = self.runner(["/usr/bin/systemctl", "--user", *arguments], env=self.env, timeout=100)
        if result.returncode:
            raise Refusal("unavailable", "unavailable", "inspect", 6)
        return result.stdout.decode("utf-8", "replace")

    def look(self):
        """Which of them systemd has loaded, which of those run, and which it keeps as failed. One that it has from
        another file, or with somebody's additions, is not the start's own. While the updater's job is at work, with
        its lock or before it has it, nothing is to be stopped."""
        blocks = [dict(line.partition("=")[::2] for line in block.splitlines()) for block in self.call(
            "show", "--property=Id,LoadState,ActiveState,FragmentPath,DropInPaths", *self.names).strip().split("\n\n")]
        if [block.get("Id") for block in blocks] != self.names:
            raise Refusal("unavailable", "unavailable", "inspect", 6)
        loaded = [block for block in blocks if block["LoadState"] != "not-found"]
        if any(block["LoadState"] != "loaded" or block["DropInPaths"]
               or block["FragmentPath"] != str(self.folder / block["Id"]) for block in loaded):
            raise Refusal("started")
        running = [block["Id"] for block in blocks if block["ActiveState"] not in ("inactive", "failed")]
        if any(name.startswith(STARTED_UPDATER_JOB) for name in running):
            raise Refusal("in_use")
        return ([block["Id"] for block in loaded], running,
                [block["Id"] for block in blocks if block["ActiveState"] == "failed"])

    def stop(self):
        loaded, running, _failed = self.look()
        if loaded or running:  # one whose file somebody deleted can still run
            self.call("stop", *(name for name in self.names if name in {*loaded, *running}))
        _loaded, running, failed = self.look()
        if running:
            raise Refusal("unavailable", "unavailable", "inspect", 6)
        if failed:  # systemd keeps the name of a failed one, and the next start takes only names it doesn't know
            self.call("reset-failed", *failed)

    def disable(self):
        """Takes their links in *.wants away. Returns those whose file is here."""
        here = [name for name in self.names if _named_file(self.folder / name, self.start[name])]
        if here:
            self.call("disable", *here)
        return here

    def remove(self, here):
        if here:
            for name in here:
                (self.folder / name).unlink()
            descriptor = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        self.call("daemon-reload")


def _first_team_check(home):
    # The next guide refuses a first-team folder that holds anything; it is never removed.
    path = home / "claudfather-projects/first-team"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise Refusal("first_team_not_empty") from None
    if not stat.S_ISDIR(info.st_mode) or os.listdir(path):
        raise Refusal("first_team_not_empty")


def _purge(parent, name, device):
    # Never follows a link and never leaves the device: a directory on another device is
    # refused before anything in it is removed. Safe to run again over what an earlier run left.
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_dev != device:
        raise Refusal("unknown_content")
    for _top, directories, files, descriptor in os.fwalk(name, dir_fd=parent, topdown=True, follow_symlinks=False):
        if os.fstat(descriptor).st_dev != device:
            raise Refusal("unknown_content")
        for file in files:
            os.unlink(file, dir_fd=descriptor)
        keep = []
        for directory_name in directories:
            member = os.stat(directory_name, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(member.st_mode):
                os.unlink(directory_name, dir_fd=descriptor)
            elif member.st_dev != device:
                raise Refusal("unknown_content")
            else:
                keep.append(directory_name)
        directories[:] = keep
    for _top, directories, _files, descriptor in os.fwalk(name, dir_fd=parent, topdown=False, follow_symlinks=False):
        for directory_name in directories:
            os.rmdir(directory_name, dir_fd=descriptor)
    os.rmdir(name, dir_fd=parent)


def start_again_execute(action, value, deadline):
    write = action == "start-again"
    holds, units = [], None
    try:
        home = account_profile(value["expected_uid"])
        python = independent_python()
        family = home / ".local/share/claudlobby-browser"
        for path in (home / ".local", home / ".local/share", family):
            if not directory(path, private=path == family):
                return {"state": "absent", "next": "prepare"}
        if platform.system() == "Darwin" and admitted_darwin_profile(value["expected_uid"]).root != family / "runtime/profile":
            raise Refusal("account_changed")
        device = family.lstat().st_dev
        top = set(os.listdir(family))
        components = set(COMPONENTS)
        if top - components - {"start-again"} - ({"runtime"} if platform.system() == "Darwin" else set()):
            raise Refusal("unknown_content")
        unfinished = family / "start-again"
        partial = "start-again" in top
        if partial:
            # Looked for first: after install/ has moved, nothing else shows a computer was prepared.
            directory(unfinished, private=True)
            if unfinished.lstat().st_dev != device:
                raise Refusal("unknown_content")
            holder = _lock_folder(unfinished, write)
            holds.append(holder)
            inside = set(os.listdir(unfinished))
            if inside - set(START_AGAIN_ORDER) or inside & top:
                raise Refusal("unknown_content")
            for name in inside:  # once install/ is moved too, all was looked at, and data/'s record may be deleted
                served = name == "data" and ("install" not in top or _ran(_own_start(family, home, unfinished / "data")))
                _member(unfinished / name, "ran" if served else COMPONENTS[name], device)
            if "install" not in top and top & components:
                raise Refusal("unknown_content")
        elif not top & components:
            return {"state": "absent", "next": "prepare"}
        elif "install" not in top:
            raise Refusal("unknown_content")
        if "install" in top:
            install, data = family / "install", family / "data"
            # Under the locks, in this order: preparation, runtime use, update, the owner
            # connection, Preview, a sign-in. Held through the last rename.
            held = _take(install / "preparation.lock", write, True)
            if held is None:
                raise Refusal("identity_changed")
            holds.append(held)
            base = data if "data" in top else unfinished / "data" if partial and "data" in inside else None
            start = {}
            if base is not None:
                directory(base, private=True)
                start = _own_start(family, home, base)
                for relative in START_AGAIN_LOCKS:
                    if _ran(start) and relative in SERVICE_LOCKS:
                        continue
                    parent = base
                    for part in relative.split("/")[:-1]:
                        parent = parent / part
                        if not directory(parent, private=True):
                            break
                    else:
                        found = _take(base / relative, write)
                        if found is not None and write:
                            holds.append(found)
                        elif found is not None:
                            os.close(found)
            ref = _recorded_ref(install, value["source_revision"])
            if base is not None and _own_start(family, home, base) != start:  # before its lock was held
                raise Refusal("in_use")
            _started_check(family, home, start)
            state = _owned_receipt(install, data, python, ref)
            if state["complete"] and (base is None or not os.path.lexists(base / "state/runtime-use.lock")):
                raise Refusal("identity_changed")
            _first_team_check(home)
            if state["complete"]:
                try:  # Edits in the checkout are somebody's own.
                    source_check(install / "src", ref, Runner(deadline, holds), fixed_environment(home))
                except Refusal as error:
                    if error.code != "source_mismatch":
                        raise
                    raise Refusal("unknown_content") from None
            for name in sorted(top & components):
                _member(family / name, "ran" if _ran(start) and name == "data" else COMPONENTS[name], device)
            if start:
                units = _Units(home, start, Runner(deadline, holds))
                _loaded, ran, _failed = units.look()
                if _job_may_come(base):
                    raise Refusal("in_use")
        if not write:
            return {"state": "eligible", "next": "start_again"}
        if units is not None:
            taken = []
            try:
                units.stop()
                for relative in SERVICE_LOCKS if _ran(start) else ():
                    found = _take(base / relative, True) if directory((base / relative).parent, private=True) else None
                    if found is not None:
                        taken.append(found)
                here = units.disable()
            except Exception:  # something else works here, or systemd doesn't answer: those that ran run again
                while taken:
                    os.close(taken.pop())  # they need these locks themselves
                if ran:
                    try:
                        units.call("start", *ran)
                    except Exception:
                        pass
                raise
            holds.extend(taken)
            units.remove(here)
        if not partial:
            try:
                os.mkdir(unfinished, 0o700)
            except FileExistsError:
                raise Refusal("preparation_in_progress", "busy", "inspect") from None
            try:
                holder = _lock_folder(unfinished, True)
            except BaseException:
                try:
                    os.rmdir(unfinished)
                except OSError:
                    pass
                raise
            holds.append(holder)
        parent = os.open(family, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        holds.append(parent)
        os.fsync(parent)
        for name in START_AGAIN_ORDER:
            if name in top:
                os.rename(name, name, src_dir_fd=parent, dst_dir_fd=holder)
                os.fsync(holder)
                os.fsync(parent)
        for name in START_AGAIN_ORDER:
            if name in top or partial and name in inside:
                _purge(holder, name, device)
        os.rmdir("start-again", dir_fd=parent)
        os.fsync(parent)
        return {"state": "removed", "next": "prepare"}
    except Refusal as error:
        if error.code == "existing_installation":
            raise Refusal("unknown_content") from None
        raise
    finally:
        for descriptor in reversed(holds):
            os.close(descriptor)


def main(action, fd=0):
    os.umask(0o077)
    operation = "host-install-v1" if action == "prepare" else "host-install-status-v1"
    deadline = STARTED + BUDGETS[action]
    revision, uid, binding_hash = None, None, None
    exit_code = 0
    def interrupted(_number, _frame):
        raise unavailable()
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGALRM, interrupted)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline - time.monotonic() - 4))
    try:
        value = request(fd, deadline)
        state, code, next_step, prepared, revision, uid, binding_hash = execute(action, value, deadline)
    except Refusal as error:
        state, code, next_step, prepared = error.state, error.code, error.next_step, False
        revision, uid, binding_hash = getattr(error, "identity", (None, None, None))
        exit_code = error.exit_code
    except Exception:
        state, code, next_step, prepared, exit_code = "unavailable", "inspection_unavailable", "inspect", False, 6
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    result = {"schema_version": 1, "operation": operation, "source_revision": revision,
              "account_uid": uid, "binding_sha256": binding_hash, "state": state, "code": code,
              "prepared": prepared, "activated": False, "next": next_step}
    output = (json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    if len(output) > 8192:
        raise RuntimeError()
    sys.stdout.buffer.write(output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(update_main(sys.argv[1]) if sys.argv[1] in UPDATE_ACTIONS or sys.argv[1] in START_AGAIN_ACTIONS
                     else main(sys.argv[1]))
# END EMBEDDED PYTHON
FIXED_OPERATION_PYTHON
if [ "$(/usr/bin/uname -s 2>/dev/null)" = Darwin ]; then
    unset BASH_ENV ENV
    exec /bin/bash /dev/fd/4 "$1" 4<<'DARWIN_OPERATION_LAUNCHER' 2>/dev/null
# BEGIN DARWIN EXISTING PYTHON SHELL
# Reuse this exact block in installer/guide; it consumes no standard input.
DARWIN_RUNTIME_PROFILE=darwin15-arm64-py31216-git2561-tmux38-jq182-v1
DARWIN_RUNTIME_PYTHON_SHA=54788b15120aa4f534da3f59b59f46658a9bfdc3d3d9c8b3af1459002e307c90
darwin_clean_loader_environment() {
    local selector
    for selector in "${!DYLD_@}" "${!LD_@}"; do
        [ -z "$selector" ] || unset "$selector" || return 6
    done
    unset PYTHONPATH PYTHONHOME BASH_ENV ENV
}
darwin_native() {
    local path="$1" actual="$1" facts mode
    if [ "$path" = /usr/bin/tar ] && [ -L "$path" ]; then
        [ "$(/usr/bin/readlink "$path" </dev/null)" = bsdtar ] || [ "$(/usr/bin/readlink "$path" </dev/null)" = /usr/bin/bsdtar ] || return 6
        actual=/usr/bin/bsdtar
    else
        [ ! -L "$path" ] || return 6
    fi
    [ -f "$actual" ] && [ -x "$actual" ] || return 6
    facts=$(/usr/bin/stat -L -f '%u:%Lp' "$actual" </dev/null) || return 6
    case "$facts" in 0:*) ;; *) return 6 ;; esac
    mode=${facts#*:}
    [[ "$mode" =~ ^[0-7]{3,4}$ ]] && (( (8#$mode & 8#022) == 0 )) || return 6
    /usr/bin/codesign --verify --strict -R '=anchor apple' "$actual" </dev/null >/dev/null 2>&1 || return 6
}
darwin_hash() {
    local output
    output=$(/usr/bin/openssl dgst -sha256 "$1" </dev/null) || return 6
    output=${output##* }
    [[ "$output" =~ ^[0-9a-f]{64}$ ]] || return 6
    printf '%s' "$output"
}
darwin_identity() {
    local expected_uid="$1" expected_account="${2-}" record key value native_uid native_account major
    darwin_clean_loader_environment || return 6
    for value in /usr/bin/stat /usr/bin/codesign /usr/bin/id /usr/bin/dscl /usr/bin/uname /usr/bin/sw_vers /usr/bin/openssl /usr/bin/false /usr/bin/env; do
        darwin_native "$value" || return 6
    done
    [ "$(/usr/bin/uname -s </dev/null)" = Darwin ] && [ "$(/usr/bin/uname -m </dev/null)" = arm64 ] || return 6
    major=$(/usr/bin/sw_vers -productVersion </dev/null) || return 6; major=${major%%.*}
    [[ "$major" =~ ^[0-9]{1,3}$ ]] && [ "$major" -ge 15 ] || return 6
    native_uid=$(/usr/bin/id -u </dev/null) || return 6; [ "$native_uid" != 0 ] && [ "$native_uid" = "$(/usr/bin/id -ru </dev/null)" ] && [ "$native_uid" = "$expected_uid" ] || return 6
    native_account=$(/usr/bin/id -un </dev/null) || return 6
    [[ "$native_account" =~ ^[A-Za-z_][A-Za-z0-9._-]{0,63}$ ]] || return 6
    [ -z "$expected_account" ] || [ "$native_account" = "$expected_account" ] || return 6
    DARWIN_RUNTIME_HOME=; DARWIN_RUNTIME_UID=; DARWIN_RUNTIME_ACCOUNT="$native_account"
    record=$(/usr/bin/dscl . -read "/Users/$native_account" NFSHomeDirectory UniqueID </dev/null) || return 6
    while IFS=' ' read -r key value; do
        case "$key" in NFSHomeDirectory:) DARWIN_RUNTIME_HOME="$value" ;; UniqueID:) DARWIN_RUNTIME_UID="$value" ;; *) return 6 ;; esac
    done <<< "$record"
    [ "$DARWIN_RUNTIME_UID" = "$native_uid" ] || return 6
    [[ "$DARWIN_RUNTIME_HOME" =~ ^/[A-Za-z0-9_./-]+$ ]] && [ "$DARWIN_RUNTIME_HOME" != / ] || return 6
    case "$DARWIN_RUNTIME_HOME/" in */../*|*/./*|*//*) return 6 ;; esac
    [ -d "$DARWIN_RUNTIME_HOME" ] && [ ! -L "$DARWIN_RUNTIME_HOME" ] || return 6
    [ "$(/usr/bin/stat -f %u "$DARWIN_RUNTIME_HOME" </dev/null)" = "$native_uid" ] || return 6
    local ancestor="$DARWIN_RUNTIME_HOME" facts perms
    while [ "$ancestor" != / ]; do
        [ -d "$ancestor" ] && [ ! -L "$ancestor" ] || return 6
        facts=$(/usr/bin/stat -f '%u:%Lp' "$ancestor" </dev/null) || return 6
        case "$facts" in "$native_uid":*|0:*) ;; *) return 6 ;; esac
        perms=${facts#*:}; [[ "$perms" =~ ^[0-7]{3,4}$ ]] && (( (8#$perms & 8#022) == 0 )) || return 6
        ancestor=${ancestor%/*}; [ -n "$ancestor" ] || ancestor=/
    done
    DARWIN_RUNTIME_BASE="$DARWIN_RUNTIME_HOME/.local/share/claudlobby-browser/runtime"
    DARWIN_RUNTIME_ROOT="$DARWIN_RUNTIME_BASE/profile"
}
darwin_python_identity() {
    local parent="$DARWIN_RUNTIME_PYTHON" facts mode
    while [ "$parent" != / ]; do
        [ ! -L "$parent" ] || return 6
        facts=$(/usr/bin/stat -f '%u:%Lp' "$parent" </dev/null) || return 6
        case "$facts" in "$DARWIN_RUNTIME_UID":*|0:*) ;; *) return 6 ;; esac
        mode=${facts#*:}; [[ "$mode" =~ ^[0-7]{3,4}$ ]] && (( (8#$mode & 8#022) == 0 )) || return 6
        parent=${parent%/*}; [ -n "$parent" ] || parent=/
    done
    [ -f "$DARWIN_RUNTIME_PYTHON" ] && [ -x "$DARWIN_RUNTIME_PYTHON" ] || return 6
    [ "$(/usr/bin/stat -f %l "$DARWIN_RUNTIME_PYTHON" </dev/null)" = 1 ] || return 6
    [ "$(darwin_hash "$DARWIN_RUNTIME_PYTHON")" = "$DARWIN_RUNTIME_PYTHON_SHA" ] || return 6
}
darwin_existing_python() {
    darwin_identity "$1" "${2-}" || return 6
    DARWIN_RUNTIME_PYTHON="$DARWIN_RUNTIME_ROOT/python/bin/python3.12"
    darwin_python_identity || return 6
    [ -f "$DARWIN_RUNTIME_ROOT/receipt.json" ] && [ ! -L "$DARWIN_RUNTIME_ROOT/receipt.json" ] || return 6
}
# END DARWIN EXISTING PYTHON SHELL
operation=host-install-v1
case "$1" in
    status) operation=host-install-status-v1 ;;
    update-status) operation=host-update-status-v1 ;;
    update) operation=host-update-v1 ;;
    update-continue) operation=host-update-continue-v1 ;;
    start-again-status) operation=host-start-again-status-v1 ;;
    start-again) operation=host-start-again-v1 ;;
esac
if ! darwin_existing_python "$(/usr/bin/id -u)"; then
    case "$operation" in
        host-install-v1|host-install-status-v1)
            printf '{"account_uid":null,"activated":false,"binding_sha256":null,"code":"runtime_not_admitted","next":"inspect","operation":"%s","prepared":false,"schema_version":1,"source_revision":null,"state":"unavailable"}\n' "$operation" ;;
        *) printf '{"code":"unavailable","operation":"%s","schema_version":1,"state":"unavailable"}\n' "$operation" ;;
    esac
    exit 6
fi
exec "$DARWIN_RUNTIME_PYTHON" -I -B /dev/fd/3 "$1" 4<&-
DARWIN_OPERATION_LAUNCHER
fi
if [ ! -x /usr/bin/python3 ]; then refuse prerequisite_missing stop unavailable; exit 6; fi
/usr/bin/python3 -I -B /dev/fd/3 "$1" 2>/dev/null
