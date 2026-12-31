# Candidate Ubuntu24 root preinstall bundle, never an installed user-module import.
# Public verbs inspect/apply/status consume one canonical ASCII JSON line + EOF.
# inspect: schema_version, request_id (UUID), artifact_sha256 (this whole file),
# selection {account,uid,node_key}, kind system|index-refresh|ingress; core derives
# full retained {account,uid,gid,home,node_key,profile_id} only for a new inspect.
# apply: exact original full selection, digest and decision=approve; no edited plan.
# status: original minimal selection, UUID and artifact pin; never derives context.
# A UUID past planned is permanently one-shot, unknowns included. A planned
# record past expiry may be removed: its id then answers original_receipt_absent
# and a new inspect proposes afresh, so an old approval binds only an identical
# digest (else proposal_conflict) and no effect can replay.
# The team account claudlobby is adopted when it conforms, or, absent, a system
# proposal plans one fixed useradd that the worker runs once, before apt. Its
# id must be the next id this leaf computes. Other accounts are unchanged.
# A completed system request leaves one public root-owned note for its account
# (SETTLED/<uid>.json); the next admitted system request removes it first.
# Trust entry: authenticated root transport must pin these exact bytes in a
# root-owned, non-user-writable regular file before invoking this bundle.
# Private worker/hook additionally require the retained fixed artifact/receipt.
# Native apt2.8 hook coverage/order, systemd255 survival, native LocalAPI and cold
# Ubuntu behavior remain UNQUALIFIED RELEASE GATES; fixture success proves none.

import os
import sys
import re
import itertools
import json
import time
import uuid
import stat
import pwd
import grp
import hashlib
import fcntl
import socket
import struct
import http.client
import subprocess
import tempfile
import concurrent.futures
import signal
import shutil
import urllib.request
import zipfile
import platform
import select
from pathlib import Path

STORE = Path("/var/lib/claudlobby-browser-system/v1")
OWNER = 0
LIMIT = 262144
TTL = 600
RECORD_BUDGET = LIMIT // 4
MANAGER_POLLS = 20
SEEDS = ("git", "python3-venv", "ca-certificates", "tmux", "jq", "gh")
# Packages setup goes on without when the computer's package sources lack them. The
# plan drops them and the card says so; every other seed still refuses the whole step.
OPTIONAL = ("gh",)
DROPPED = []
# The browser that takes a picture of a page for an approval card (claudlobby/page_picture.py):
# one version, by hash, and the libraries and fonts it needs, all in one folder of root's own.
# They are never installed as packages, and a unit of its own fetches them once the card has
# completed: nothing here can hold up a card, fail it or stand in the way of the next one.
PAGE_BROWSER = {"version": "159.0.8154.112",
    "amd64": ("linux64", 131970436, "698e182d4e1144476a76e1453057a7cd8b4a5532270ff8813942df620b02a802"),
    "arm64": ("linux-arm64", 130065932, "c9133d3f2ab193c266b6b5611e65d30813c8168896e15d00440df4030757bd00")}
PAGE_BROWSER_SEEDS = ("libnss3", "libatk-bridge2.0-0t64", "libgbm1", "libxkbcommon0", "libasound2t64", "libxcomposite1",
    "libxdamage1", "libxfixes3", "libxrandr2", "fonts-liberation", "fonts-noto-color-emoji")
PAGE_BROWSER_SOURCE = "https://storage.googleapis.com/chrome-for-testing-public/"
PAGE_BROWSER_HOME = Path("/opt/claudlobby-page-browser")
PAGE_BROWSER_ENTRY = Path("/etc/apparmor.d/claudlobby-page-browser")
PAGE_BROWSER_UNIT = "claudlobby-page-browser-install.service"
PAGE_BROWSER_SECONDS = 600
PAGE_BROWSER_TRIES = 3
# Admitted Tailscale releases: native_versions (plane/native_versions.py, sealed into
# this artifact as its own module). The stamp is a compatibility gate, not native proof.
SOCKET = "/var/run/tailscale/tailscaled.sock"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C",
       "DEBIAN_FRONTEND": "noninteractive"}
SHA = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[A-Za-z0-9.+:~_-]+")
TERMINAL = {"completed", "failed_partial", "conflict"}
GH_LINE = "Installs GitHub's tool (gh), so your team can use GitHub later. No account needed."
GH_PRESENT_LINE = "GitHub's tool (gh) is already installed on this computer."
GH_DROPPED_LINE = ("GitHub's tool (gh) is not in this computer's package sources, so setup goes on without it. "
    "Linking GitHub later will say the tool is missing.")
DISCLOSURE = (GH_LINE + " Native apt resolves, downloads, verifies and installs the exact listed transaction. "
    "Existing apt hooks and package maintainer scripts/triggers execute as root and may change "
    "or restart services. Earlier hooks may execute even if our verifier refuses. Local "
    "conffiles are kept with --force-confdef and --force-confold. Selected-user lingering may "
    "start that accounts enabled user services. No automatic repair, rollback or replay.")
PAGE_BROWSER_DISCLOSURE = ("Once this has completed, a browser that only takes pictures of your teams' pages for you to see is, unless this "
    "version is there already, fetched in the background: chrome-headless-shell " + PAGE_BROWSER["version"] + " from storage.googleapis.com, checked by its "
    "sha256 (" + PAGE_BROWSER["amd64"][2] + " on amd64, " + PAGE_BROWSER["arm64"][2] + " on arm64), and the listed libraries "
    "and fonts from this computer's own package sources, checked by apt and not installed. All of it goes into "
    "/opt/claudlobby-page-browser, owned by root, with one AppArmor entry under which its own sandbox can start. "
    "It is not updated by itself. If it can't be fetched, everything else works without it.")
PAGE_BROWSER_NONE_DISCLOSURE = ("No browser for pictures of your teams' pages: its libraries could not all be looked up on this "
    "computer. Everything else works without it.")
# Serve target is a root-owned socket; a relay reaches the account listener as that account.
RELAY_PROXY = "/usr/lib/systemd/systemd-socket-proxyd"
RELAY_DIR = Path("/etc/systemd/system")
RELAY_RUN = "/run"
RELAY_TAIL = "/.local/share/claudlobby-browser/data/state/owner/owner.sock"
RELAY_SAFE = re.compile(r"[A-Za-z0-9._/-]+")
RELAY_TEMPORARY = re.compile(r"\.claudlobby-[a-z0-9_]{8}")  # tempfile.mkstemp(prefix=".claudlobby-")
RELAY_DISCLOSURE = ("Installs a root-owned socket and a relay service that runs as the selected account, then "
    "reloads the system manager (systemctl daemon-reload) and enables the socket.")
# The system step's settled receipt: written only when a system request completed for an
# account, removed when the next one is admitted, and read by that account's own
# update-status (host-install-v1.sh), which cannot read the private STORE. Root-owned,
# mode 0644 in a root-owned 0755 folder; one <uid>.json per account.
SETTLED = Path("/var/lib/claudlobby-browser-system-settled")
SETTLED_DISCLOSURE = ("When this completes, a root-owned note that local accounts can read records that it "
    "completed for the selected account with these exact bytes.")
APT_ACTIVITY = ("/var/log/dpkg.log", "/var/log/apt/term.log", "/var/cache/apt/archives",
                "/var/cache/apt/archives/partial", "/var/lib/apt/lists/partial")
TEAM = "claudlobby"
TEAM_HOME = "/home/claudlobby"
TEAM_DISCLOSURE = ("Creates or uses the local account claudlobby: its own group only, folder /home/claudlobby "
    "that only it can open, shell /bin/bash, locked password, no expiry, no subordinate IDs. Setup adds it "
    "to no other group and writes no sudo rule. Lingering starts its user services at boot. Anyone your "
    "Tailscale access controls let sign in to this computer as a non-root account can also sign in as "
    "claudlobby. Setup never removes this account.")
# Fixed root paths the team account checks read; nothing on the wire moves them.
PATHS = {"passwd": "/etc/passwd", "group": "/etc/group", "shadow": "/etc/shadow", "subuid": "/etc/subuid",
         "subgid": "/etc/subgid", "nsswitch": "/etc/nsswitch.conf", "home": TEAM_HOME, "gshadow": "/etc/gshadow",
         "sudoers": "/etc/sudoers", "sudoers.d": "/etc/sudoers.d",
         "mail": "/var/mail/" + TEAM, "proc": "/proc", "run": "/run/user"}


class Refusal(Exception):
    def __init__(self, code):
        self.code = code


def require(ok, code):
    if not ok:
        raise Refusal(code)


class VersionRefusal(Refusal):
    # native_version_unqualified with the validated tokens a client shows: the
    # release found and the minimum, never the daemon's own text.
    def __init__(self, stamp):
        super().__init__("native_version_unqualified")
        self.detail = native_versions.refusal(stamp)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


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


def valid_uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def validate_selection(s, full=False):
    require(type(s) is dict and set(s) == ({"account", "uid", "node_key", "gid", "home", "profile_id"} if full else {"account", "uid", "node_key"}), "invalid_selection")
    require(type(s["account"]) is str and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", s["account"]), "invalid_selection")
    require(all(type(s[k]) is int and 0 < s[k] < 2**32 - 1 for k in (("uid", "gid") if full else ("uid",))), "invalid_selection")
    require(type(s["node_key"]) is str and re.fullmatch(r"nodekey:[0-9a-f]{64}", s["node_key"]), "invalid_selection")
    if full:
        require(type(s["home"]) is str and s["home"].startswith("/") and len(s["home"]) < 180
                and str(Path(s["home"])) == s["home"] and not any(p in (".", "..") for p in s["home"].split("/"))
                and s["home"] != "/" and re.fullmatch(r"/[A-Za-z0-9_./-]+", s["home"]), "invalid_selection")
        require(type(s["profile_id"]) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", s["profile_id"]), "invalid_selection")
    return s


PUBLICATION_KINDS = ("workspace-entry-publish", "workspace-entry-unpublish")


def validate_request(verb, value):
    base = {"schema_version", "request_id", "artifact_sha256", "selection"}
    fields = base | ({"kind"} if verb == "inspect" else {"digest", "decision"} if verb == "apply" else set())
    require(type(value) is dict and set(value) == fields, "invalid_request")
    require(type(value["schema_version"]) is int and value["schema_version"] == 1, "invalid_request")
    require(valid_uuid(value["request_id"]) and type(value["artifact_sha256"]) is str
            and SHA.fullmatch(value["artifact_sha256"]), "invalid_request")
    validate_selection(value["selection"], full=verb == "apply")
    if verb == "inspect":
        require(value["kind"] in ("system", "index-refresh", "ingress", *TRIAL_PHASES, *PUBLICATION_KINDS), "invalid_request")
    if verb == "apply":
        require(value["decision"] == "approve" and type(value["digest"]) is str
                and SHA.fullmatch(value["digest"]), "invalid_request")
    return value


def read_request(verb, fd=0):
    raw = bytearray(); deadline = time.monotonic() + 5
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0 and select.select([fd], [], [], remaining)[0], "invalid_request")
        part = os.read(fd, 4097 - len(raw))
        if not part:
            break
        raw.extend(part)
        require(len(raw) <= 4096, "invalid_request")
    require(raw.endswith(b"\n") and raw.count(b"\n") == 1
            and all(32 <= c <= 126 for c in raw[:-1]), "invalid_request")
    value = validate_request(verb, decode(raw))
    require(bytes(raw) == canonical(value) + b"\n", "invalid_request")
    return value


def trusted_parents(path):
    for parent in reversed(path.parents):
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == OWNER
                and not info.st_mode & 0o022, "unsafe_parent")


def read_file(path, limit=LIMIT, mode=0o600, links=1):
    trusted_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and info.st_nlink == links
                and stat.S_IMODE(info.st_mode) == mode and info.st_size <= limit, "unsafe_file")
        raw = os.read(fd, limit + 1)
        require(len(raw) <= limit, "oversize_file")
        return raw
    finally:
        os.close(fd)


def directory(path, create=False):
    trusted_parents(path)
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == OWNER
            and stat.S_IMODE(info.st_mode) == 0o700, "unsafe_store")


def sync_directory():
    fd = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_file(path, raw, mode=0o600):
    require(path.parent == STORE and len(raw) <= LIMIT, "invalid_internal_path")
    if path.exists() or path.is_symlink():
        read_file(path, mode=mode)
    fd, name = tempfile.mkstemp(prefix=".write-", dir=STORE)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path); sync_directory()
    finally:
        if os.path.exists(name):
            os.unlink(name)


def lock_store(create=False, blocking=False):
    if create:
        for path in (STORE.parent, STORE):
            directory(path, True)
    else:
        directory(STORE)
    path = STORE / "transition.lock"
    trusted_parents(path)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0)
    fd = os.open(path, flags, 0o600)
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600, "unsafe_lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(fd); raise Refusal("transition_busy") from None
    return fd


def receipt_path(request_id):
    require(valid_uuid(request_id), "invalid_request")
    return STORE / (request_id + ".json")


def load(request_id):
    value = decode(read_file(receipt_path(request_id)))
    require(type(value) is dict and value.get("schema_version") == 1
            and value.get("request_id") == request_id and value.get("digest") == digest(value.get("proposal")), "unsafe_receipt")
    return value


def save(record):
    write_file(receipt_path(record["request_id"]), canonical(record))


def settled_folder(create=False):
    # Root's own folder, never a link. A root-owned folder with a narrower mode (0700, 0750)
    # is set back to 0755 through its own descriptor; one that others could ever write (or
    # with any bit beyond 0755) may hold planted entries and is refused.
    trusted_parents(SETTLED)
    if create:
        try:
            SETTLED.mkdir(mode=0o755)
        except FileExistsError:
            pass
    info = SETTLED.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == OWNER
            and not stat.S_IMODE(info.st_mode) & ~0o755, "unsafe_settled")
    if stat.S_IMODE(info.st_mode) != 0o755:
        fd = os.open(SETTLED, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(fd)
            require((opened.st_dev, opened.st_ino, opened.st_uid) == (info.st_dev, info.st_ino, OWNER),
                    "unsafe_settled")
            os.fchmod(fd, 0o755)
        finally:
            os.close(fd)
        info = SETTLED.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == OWNER
            and stat.S_IMODE(info.st_mode) == 0o755, "unsafe_settled")


def sync_settled():
    fd = os.open(SETTLED, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def unsettle(selection):
    # Before a system request's first effect: its account reads unsettled until it completes.
    if not (SETTLED.exists() or SETTLED.is_symlink()):
        return
    settled_folder()
    try:
        os.unlink(SETTLED / (str(selection["uid"]) + ".json"))
    except FileNotFoundError:
        return
    sync_settled()


def settle(record):
    # Only after a system request completed: everything this note names is what it verified.
    settled_folder(True)
    selected = record["selection"]
    raw = canonical({"schema_version": 1, "kind": "system", "request_id": record["request_id"],
        "artifact_sha256": record["artifact_sha256"], "account": selected["account"], "uid": selected["uid"],
        "home": selected["home"], "node_key": selected["node_key"], "completed_at": int(time.time())})
    fd, name = tempfile.mkstemp(prefix=".write-", dir=SETTLED)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, SETTLED / (str(selected["uid"]) + ".json")); sync_settled()
    finally:
        if os.path.exists(name):
            os.unlink(name)


def artifact_path(sha):
    require(type(sha) is str and SHA.fullmatch(sha), "invalid_artifact")
    return STORE / ("bundle-" + sha + ".sh")


def verify_artifact(path, sha):
    raw = read_file(path, mode=0o500)
    require(hashlib.sha256(raw).hexdigest() == sha, "artifact_mismatch")
    return raw


def native(argv, effect=False, timeout=15):
    # All argv originate below; no wire field becomes a command or option.
    binary = Path(argv[0]).resolve(strict=True)
    trusted_parents(binary)
    info = binary.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and not info.st_mode & 0o022, "unsafe_native_binary")
    if effect:
        # apt/logind are manager-owned worker effects, with no frontend timeout.
        child_env = dict(ENV)
        invocation = os.environ.get("INVOCATION_ID", "")
        if re.fullmatch(r"[0-9a-f]{32}", invocation):
            child_env["INVOCATION_ID"] = invocation
        return subprocess.run(argv, env=child_env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(argv, env=ENV, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL, timeout=timeout)
        require(output.tell() <= 8 * 1024 * 1024, "native_output_oversize")
        output.seek(0); text = output.read().decode("utf-8", "strict")
    require(result.returncode == 0, "native_inspection_failed")
    return text


class LocalAPI:
    def __call__(self, method, endpoint, body=None, etag=None):
        require((method, endpoint) in {("GET", "status"), ("GET", "profiles/current"),
            ("GET", "serve-config"), ("POST", "serve-config")}, "invalid_native_operation")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); sock.settimeout(10)
        try:
            sock.connect(SOCKET)
            pid, uid, gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            require(uid == 0 and pid > 1, "not_native_root_daemon")
            executable = Path("/proc") / str(pid) / "exe"
            binary = executable.resolve(strict=True)
            require(binary.name == "tailscaled", "not_native_daemon")
            trusted_parents(binary)
            info = binary.stat()
            require(info.st_uid == 0 and not info.st_mode & 0o022, "unsafe_native_daemon")
            socket_path = Path(SOCKET).resolve(strict=True)
            trusted_parents(socket_path); socket_info = socket_path.lstat()
            require(stat.S_ISSOCK(socket_info.st_mode) and socket_info.st_uid == 0
                    and info.st_size <= 128 * 1024 * 1024, "unsafe_native_identity")
            h = hashlib.sha256()
            with binary.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
            proc_stat = (Path("/proc") / str(pid) / "stat").read_text()
            start = proc_stat.rsplit(")", 1)[1].split()[19]
            self.identity = {"pid": pid, "start": start, "binary_sha256": h.hexdigest(),
                "binary": [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size],
                "socket": [socket_info.st_dev, socket_info.st_ino, socket_info.st_ctime_ns]}
            conn = http.client.HTTPConnection("local-tailscaled.sock", timeout=10); conn.sock = sock
            headers = {"Host": "local-tailscaled.sock", "Content-Type": "application/json"}
            if method == "POST":
                require(type(etag) is str and 0 < len(etag) <= 256 and "\r" not in etag and "\n" not in etag, "missing_etag")
                headers["If-Match"] = etag
            conn.request(method, "/localapi/v0/" + endpoint, body=canonical(body) if body is not None else None, headers=headers)
            response = conn.getresponse(); raw = response.read(LIMIT + 1)
            require(len(raw) <= LIMIT, "native_response_oversize")
            return response.status, response.getheader("ETag"), decode(raw) if raw and response.status == 200 else None
        finally:
            sock.close()


def api_get(api, endpoint):
    code, etag, value = api("GET", endpoint)
    require(code == 200, "native_api_unavailable")
    return etag, value


def derive_selection(selected, api):
    validate_selection(selected)
    # An absent team account has the ids it will be made with: gid = uid.
    planned = selected["account"] == TEAM and lookup(pwd.getpwnam, TEAM) is None
    if planned:
        gid, home = selected["uid"], TEAM_HOME
    else:
        if selected["account"] == TEAM:
            team_policy()  # a present team account is used only when it conforms
        account = pwd.getpwnam(selected["account"])
        require(account.pw_name == selected["account"] and account.pw_uid == selected["uid"]
                and account.pw_uid > 0 and account.pw_shell in ("/bin/bash", "/bin/sh", "/usr/bin/bash", "/usr/bin/zsh", "/bin/zsh"), "account_changed")
        gid, home = account.pw_gid, account.pw_dir
    _, profile = api_get(api, "profiles/current")
    require(type(profile) is dict, "node_or_profile_changed")
    derived = {**selected, "gid": gid, "home": home, "profile_id": profile.get("ID")}
    validate_selection(derived, full=True)
    # Existing full binding owns native OS/account/node/profile/daemon policy.
    # Inspect repeats it while constructing the retained proposal.
    binding(derived, api, True) if planned else binding(derived, api)
    return derived


def binding(selection, api, planned=False):
    require(os.geteuid() == 0 and platform.system() == "Linux" and platform.machine() in ("x86_64", "aarch64"), "unsupported_root_profile")
    os_release = Path("/etc/os-release").read_text()
    require(re.search(r"^ID=ubuntu$", os_release, re.M) and re.search(r"^VERSION_ID=\"24.04\"$", os_release, re.M), "unsupported_os")
    if planned and selection["account"] == TEAM and lookup(pwd.getpwnam, TEAM) is None:
        # Planned: the worker makes it with exactly these ids. The output is
        # the same, so bindings before and after useradd compare equal.
        require((selection["gid"], selection["home"]) == (selection["uid"], TEAM_HOME), "account_changed")
    else:
        account = pwd.getpwnam(selection["account"])
        require((account.pw_uid, account.pw_gid, account.pw_dir) == (selection["uid"], selection["gid"], selection["home"])
                and account.pw_shell in ("/bin/bash", "/bin/sh", "/usr/bin/bash", "/usr/bin/zsh", "/bin/zsh"), "account_changed")
    _, status = api_get(api, "status")
    daemon = dict(getattr(api, "identity", {}))
    _, profile = api_get(api, "profiles/current")
    require(daemon and daemon == getattr(api, "identity", None), "native_daemon_changed")
    require(type(status) is dict and type(profile) is dict and status.get("BackendState") == "Running"
            and status.get("TUN") is True and status.get("Self", {}).get("PublicKey") == selection["node_key"]
            and profile.get("ID") == selection["profile_id"], "node_or_profile_changed")
    version = status.get("Version", "")
    if not native_versions.qualified(version):
        raise VersionRefusal(version)
    dns = status["Self"].get("DNSName", "").rstrip(".")
    require(re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,240}[a-z0-9])?\.ts\.net", dns), "native_dns_unavailable")
    require(dns in (status.get("CertDomains") or []), "native_https_capability_required")
    return {"selection": selection, "dns": dns, "version": version,
            "profile_digest": digest(profile), "daemon": daemon, "machine": hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()}


def boot_id():
    value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    require(valid_uuid(value), "boot_identity_unavailable")
    return value


def unit_name(request_id):
    require(valid_uuid(request_id), "invalid_request")
    return "claudlobby-preinstall-" + request_id + ".service"


SYSTEMCTL = "/usr/bin/systemctl"


def unit_show(name, properties, *, timeout=None):
    options = {} if timeout is None else {"timeout": timeout}
    raw = native([SYSTEMCTL, "show", name, "--property=" + properties], **options)
    return dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)


def unit_state(name, *, timeout=None):
    return unit_show(name, "LoadState,ActiveState,SubState,InvocationID,MainPID,Result,ExecMainStatus,DropInPaths,FragmentPath", timeout=timeout)


def relay_unit(name, properties):
    return unit_show(name, ",".join(("LoadState", "ActiveState", "UnitFileState", "FragmentPath", "DropInPaths",
                                     "NeedDaemonReload") + tuple(properties)))


def manager_plan(selection):
    require(Path("/run/systemd/system").is_dir(), "system_manager_required")
    require(native([SYSTEMCTL, "--version"]).startswith("systemd 255"), "systemd_version_unqualified")
    units = {name: unit_state(name) for name in ("user@" + str(selection["uid"]) + ".service",
        "user-runtime-dir@" + str(selection["uid"]) + ".service")}
    # Ubuntu24 systemd owns these regular vendor templates. An instance or
    # /etc, /run, generated or redirected fragment is unsupported existing state.
    for name, value in units.items():
        template = name.split("@", 1)[0] + "@.service"
        fragment = Path("/usr/lib/systemd/system") / template
        drops = value.get("DropInPaths", "").split()
        allowed = {str(fragment) + ".d/" + suffix for suffix in
                   ("10-login-barrier.conf", "timeout.conf")} if template == "user@.service" else set()
        require(value.get("LoadState") == "loaded" and value.get("FragmentPath") == str(fragment)
                and len(drops) == len(set(drops)) and set(drops) <= allowed, "manager_masked_or_custom")
        # Only the two shipped ordinary-user drop-ins are admitted, never an
        # operator override. Preserve stable fragment/drop-in policy for recheck.
        for path in (fragment, *(Path(drop) for drop in drops)):
            trusted_parents(path)
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                    and not info.st_mode & 0o022, "manager_masked_or_custom")
    linger_file = Path("/var/lib/systemd/linger") / selection["account"]
    if linger_file.exists() or linger_file.is_symlink():
        trusted_parents(linger_file); info = linger_file.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & 0o022, "unsafe_linger_state")
    stable = {name: {key: value.get(key, "") for key in ("LoadState", "DropInPaths", "FragmentPath")}
              for name, value in units.items()}
    return {"linger": linger_file.exists(), "units": stable, "ordinary_user_bus": "unproved"}


def manager_runtime(selection):
    return {name: unit_state(name) for name in ("user@" + str(selection["uid"]) + ".service",
            "user-runtime-dir@" + str(selection["uid"]) + ".service")}


def wait_manager(selection, expected):
    for attempt in range(MANAGER_POLLS):
        config = manager_plan(selection)
        require(config["units"] == expected["units"], "manager_changed")
        runtime = manager_runtime(selection)
        if config["linger"] and all(value.get("ActiveState") == "active" for value in runtime.values()):
            return {"configuration": config, "runtime": runtime, "ordinary_user_bus": "unproved"}
        if attempt + 1 < MANAGER_POLLS:
            time.sleep(0.25)
    raise Refusal("manager_postcondition_unproved")


def package_health():
    require(not native(["/usr/bin/dpkg", "--audit"]).strip(), "package_intervention_required")
    raw = native(["/usr/bin/dpkg-query", "-W", "-f=${db:Status-Abbrev} ${binary:Package} ${Version} ${Architecture}\\n"])
    installed = {}
    for line in raw.splitlines():
        require(len(line) >= 4 and line[:3] in ("ii ", "hi ", "rc "), "package_intervention_required")
        fields = line[4:].split()
        require(len(fields) == 3, "package_state_unavailable")
        if line[:3] in ("ii ", "hi "):
            installed[fields[0].split(":")[0]] = {"version": fields[1], "architecture": fields[2]}
    return installed


def critical(package):
    return any(package == name or package.startswith(name + "-") for name in
               ("systemd", "dbus", "libc6", "openssh-server", "tailscale", "linux-image"))


def parse_simulation(text, architecture):
    out = []; seen = set()
    for line in text.splitlines():
        require(not line.startswith(("Remv ", "Purg ")), "package_removal_refused")
        if not line.startswith("Inst "):
            continue
        # apt appends " [pkg:arch ...]" (often " []") to entries it installs before their dependents.
        match = re.fullmatch(r"Inst ([a-z0-9][a-z0-9+.-]*)(?::([a-z0-9]+))?(?: \[([^ ]+)\])? \(([^ ]+) .*\[([a-z0-9]+)\]\)"
                             r"(?: \[(?:[a-z0-9][a-z0-9+.:-]* )*\])?", line)
        require(match is not None, "unparseable_package_plan")
        name, qualifier, old, new, arch = match.groups()
        require(not critical(name) and arch in (architecture, "all") and qualifier in (None, architecture)
                and TOKEN.fullmatch(old or "-") and TOKEN.fullmatch(new) and name not in seen, "unsupported_package_plan")
        out.append({"package": name, "old": old or "-", "new": new, "architecture": arch}); seen.add(name)
    return sorted(out, key=lambda row: row["package"])


def apt_base():
    policies = ("APT::Get::Fix-Broken", "APT::Get::Fix-Missing", "APT::Get::AllowUnauthenticated",
                "Acquire::AllowInsecureRepositories", "Acquire::AllowWeakRepositories",
                "Acquire::AllowDowngradeToInsecureRepositories", "APT::Get::allow-Downgrades",
                "APT::Get::allow-Change-Held-Packages")
    return ["/usr/bin/apt-get", "--no-install-recommends", "--no-remove"] + [part for key in policies for part in ("-o", key + "=false")]


def apt_configuration():
    require(native(["/usr/bin/apt-get", "--version"]).startswith("apt 2.8."), "apt_version_unqualified")
    config = native(["/usr/bin/apt-config", "dump"])
    truth = r"(?:1|true|yes|with|on|enable)"
    require(not re.search(r"(?:Fix-Broken|Fix-Missing).*\"" + truth + r"\"", config, re.I), "unsupported_apt_repair_or_conffile_policy")
    require(not re.search(r"(?:AllowUnauthenticated|AllowInsecureRepositories|AllowWeakRepositories|AllowDowngradeToInsecureRepositories).*\"" + truth + r"\"", config, re.I), "insecure_apt_configuration")
    for line in config.splitlines():
        match = re.fullmatch(r"\s*DPkg::Options(?:::[^ ]*)? \"([^\"]*)\";", line, re.I)
        if match and "force" in match[1].lower():
            option = match[1]
            allowed = option in ("--force-confdef", "--force-confold")
            if option.startswith("--force="):
                parts = option[8:].split(",")
                allowed = bool(parts) and set(parts) <= {"confdef", "confold"}
            require(allowed, "unsupported_apt_repair_or_conffile_policy")
    hooks = [line for line in config.splitlines() if any(k in line.lower() for k in ("pre-invoke", "post-invoke", "pre-install-pkgs"))]
    require(sum(len(x) for x in hooks) <= 16000, "hook_disclosure_oversize")
    return {"config_digest": hashlib.sha256(config.encode()).hexdigest(), "hooks": hooks}


def package_plan():
    configuration = apt_configuration()
    installed = package_health(); arch = native(["/usr/bin/dpkg", "--print-architecture"]).strip()
    require(arch in ("amd64", "arm64") and not native(["/usr/bin/dpkg", "--print-foreign-architectures"]).strip(), "foreign_architecture_refused")
    seeds = [name for name in SEEDS if name not in installed]
    DROPPED.clear()

    def simulate(names):
        return parse_simulation(native(apt_base() + ["--simulate", "install", "--"] + names), arch) if names else []
    try:
        rows = simulate(seeds)
    except Refusal as refusal:
        # Drop an optional package only when apt proves it has no candidate here: the rest of
        # the list resolves, apt's policy gives the package no candidate and a lone install
        # of it fails. Any other failure (a lock, a timeout, another package) refuses as before.
        optional = [name for name in seeds if name in OPTIONAL]
        if refusal.code != "native_inspection_failed" or not optional:
            raise
        rest = [name for name in seeds if name not in OPTIONAL]
        rows = simulate(rest)
        for name in optional:
            policy = native(["/usr/bin/apt-cache", "policy", "--", name])
            require(not re.search(r"^\s*Candidate: (?!\(none\))\S", policy, re.M), refusal.code)
            try:
                simulate([name])
            except Refusal as lone:
                require(lone.code == "native_inspection_failed", lone.code)
            else:
                raise refusal
        seeds = rest
        DROPPED.extend(optional)
    require(len(rows) <= 64 and set(seeds) <= {row["package"] for row in rows}, "unsupported_package_plan")
    holds = set(native(["/usr/bin/apt-mark", "showhold"]).split())
    for row in rows:
        require(row["package"] not in holds, "held_package_refused")
        require(row["old"] == "-" or native(["/usr/bin/dpkg", "--compare-versions", row["old"], "lt", row["new"]]) == "", "downgrade_refused")
        actual = installed.get(row["package"])
        require((actual is None and row["old"] == "-") or (actual is not None and actual["version"] == row["old"]), "package_plan_state_changed")
    return {"seeds": seeds, "actions": rows, "architecture": arch, **configuration}


def page_browser_look():
    # What apt would add for them together with this card's own packages. apt takes a second or
    # more for it, so it runs beside the package plan, and without the lock which that one holds.
    installed = package_health()
    names = [name for name in PAGE_BROWSER_SEEDS if name not in installed]
    own = [name for name in SEEDS if name not in installed and name not in DROPPED]
    return native(apt_base() + ["-o", "Debug::NoLocking=true", "--simulate", "install", "--"] + own + names) if names else ""


def page_browser_plan(packages, beside):
    # Names and exact versions, less this card's own packages.
    own = {row["package"] for row in packages["actions"]}
    try:
        # A dropped package made the first look fail, or stand for another list.
        rows = parse_simulation(page_browser_look() if DROPPED else beside.result(), packages["architecture"])
        libraries = [{key: row[key] for key in ("package", "new", "architecture")} for row in rows if row["package"] not in own]
        require(len(libraries) <= 96, "unsupported_package_plan")
    except Exception:
        return None  # No picture on this computer; the card says so and does everything else.
    return {"version": PAGE_BROWSER["version"], "libraries": libraries}


def page_browser_folder(path):
    # Explicit: the modes must not depend on the umask of whoever runs this.
    path.mkdir(exist_ok=True)
    path.chmod(0o755)


def page_browser_entry():
    return ("abi <abi/4.0>,\ninclude <tunables/global>\nprofile claudlobby-page-browser "
            + str(PAGE_BROWSER_HOME / PAGE_BROWSER["version"] / "chrome-headless-shell")
            + " flags=(unconfined) {\n  userns,\n}\n").encode("ascii")


def page_browser_fetch(target, address, size, digest_wanted):
    # From one fixed address, and only as many bytes as the reviewed file has.
    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Stay)
    until, seen, h = time.monotonic() + PAGE_BROWSER_SECONDS, 0, hashlib.sha256()
    with opener.open(address, timeout=20) as answer, open(target, "wb") as out:
        while part := answer.read1(65536):
            seen += len(part); h.update(part)
            require(seen <= size and time.monotonic() < until, "page_browser_download")
            out.write(part)
    require(seen == size and h.hexdigest() == digest_wanted, "page_browser_mismatch")


def page_browser_unpack(archive, folder, top):
    # The bytes are the reviewed ones; the names are still held to one folder of plain files.
    with zipfile.ZipFile(archive) as files:
        rows = files.infolist()
        require(len(rows) <= 1000 and sum(row.file_size for row in rows) <= 512 * 1024 * 1024, "page_browser_archive")
        for row in rows:
            parts = row.filename.rstrip("/").split("/")
            kind = row.external_attr >> 16
            require(parts[0] == top and not {"", ".", ".."} & set(parts) and stat.S_IFMT(kind) in (0, stat.S_IFREG, stat.S_IFDIR),
                    "page_browser_archive")
            place = folder.joinpath(*parts[1:])
            if row.is_dir() or len(parts) == 1:
                continue
            for parent in [*reversed(place.relative_to(folder).parents)][1:]:
                page_browser_folder(folder / parent)
            with files.open(row) as source, open(place, "xb") as out:
                shutil.copyfileobj(source, out, 1024 * 1024)
            place.chmod(0o755 if kind & 0o100 else 0o644)


def page_browser_libraries(work, folder, rows):
    # apt checks each file against this computer's signed package lists. Only unpacked: no
    # package of the computer changes, and none of their install scripts runs.
    debs = work / "debs"
    debs.mkdir(mode=0o700)
    if rows:
        names = [row["package"] + "=" + row["new"] for row in rows]
        require(subprocess.run(apt_base() + ["--quiet=2", "download", "--"] + names, env=ENV, cwd=debs, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=PAGE_BROWSER_SECONDS).returncode == 0,
                "page_browser_libraries")
    found = sorted(debs.iterdir())
    require(len(found) == len(rows), "page_browser_libraries")
    page_browser_folder(folder)
    for deb in found:
        require(native(["/usr/bin/dpkg-deb", "--extract", str(deb), str(folder)], effect=True) == 0, "page_browser_libraries")
        # A link out of the folder goes before the next package, which could write through it.
        for place in [place for place in folder.rglob("*") if place.is_symlink()
                      and not os.path.realpath(place).startswith(os.path.realpath(folder) + "/")]:
            place.unlink()
    for place in [folder, *folder.rglob("*")]:
        info = place.lstat()
        if not stat.S_ISLNK(info.st_mode):
            require(info.st_uid == OWNER and stat.S_IFMT(info.st_mode) in (stat.S_IFREG, stat.S_IFDIR), "page_browser_libraries")
            place.chmod(0o755 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o100 else 0o644)


def page_browser_install(plan, architecture):
    require(plan["version"] == PAGE_BROWSER["version"], "page_browser_version")
    platform_name, size, digest_wanted = PAGE_BROWSER[architecture]
    trusted_parents(PAGE_BROWSER_HOME)
    page_browser_folder(PAGE_BROWSER_HOME)
    final = PAGE_BROWSER_HOME / PAGE_BROWSER["version"]
    trusted_parents(final)
    if not final.exists():  # it gets this name only when it is whole
        for cut_off in PAGE_BROWSER_HOME.glob(".new-*"):  # by a restart, say; there is one such unit at a time
            shutil.rmtree(cut_off)
        require(shutil.disk_usage(PAGE_BROWSER_HOME).free >= 2 * 1024 * 1024 * 1024, "page_browser_space")
        work = Path(tempfile.mkdtemp(prefix=".new-", dir=PAGE_BROWSER_HOME))
        try:
            top = "chrome-headless-shell-" + platform_name
            page_browser_fetch(work / "archive", PAGE_BROWSER_SOURCE + PAGE_BROWSER["version"] + "/" + platform_name + "/" + top + ".zip",
                               size, digest_wanted)
            page_browser_folder(work / "files")
            page_browser_unpack(work / "archive", work / "files", top)
            page_browser_libraries(work, work / "files" / "system", plan["libraries"])
            os.sync()  # whole on the disk too, before it gets its name
            os.rename(work / "files", final)
        finally:
            shutil.rmtree(work)
    if Path("/sys/kernel/security/apparmor").is_dir():
        trusted_parents(PAGE_BROWSER_ENTRY)
        fresh = PAGE_BROWSER_ENTRY.with_name(".claudlobby-page-browser")
        fresh.unlink(missing_ok=True)
        with open(fresh, "xb") as out:
            out.write(page_browser_entry())
        fresh.chmod(0o644); os.replace(fresh, PAGE_BROWSER_ENTRY)
        require(native(["/usr/sbin/apparmor_parser", "-r", str(PAGE_BROWSER_ENTRY)], effect=True) == 0, "page_browser_entry")
    for old in PAGE_BROWSER_HOME.iterdir():
        if old.name != PAGE_BROWSER["version"]:
            shutil.rmtree(old)


def page_browser_start(record):
    # In a unit of its own: this card's unit ends now, so whatever comes next finds it over.
    # While one is fetching, systemd refuses a second of the same name.
    native(["/usr/bin/systemd-run", "--no-block", "--unit=" + PAGE_BROWSER_UNIT, "--collect", "--service-type=exec", "--property=Restart=no",
        f"--property=RuntimeMaxSec={PAGE_BROWSER_TRIES * PAGE_BROWSER_SECONDS}", "--property=UMask=0022", "--property=Nice=10",
        "--property=ProtectHome=yes", "--property=PrivateTmp=yes",
        "/bin/sh", str(artifact_path(record["artifact_sha256"])), "_page_browser", record["request_id"]])


def verify_hook(text, expected):
    lines = text.splitlines()
    require(lines and lines[0] == "VERSION 3", "apt_hook_protocol_refused")
    try:
        boundary = lines.index("", 1)
    except ValueError:
        raise Refusal("apt_hook_protocol_refused") from None
    require(all("=" in line for line in lines[1:boundary]), "apt_hook_protocol_refused")
    wanted = {row["package"]: row for row in expected}; actions = {"unpack": set(), "configure": set()}
    for line in lines[boundary + 1:]:
        fields = line.split()
        require(len(fields) == 9, "apt_hook_protocol_refused")
        name, old, oldarch, oldmulti, direction, new, arch, multi, action = fields
        require(name in wanted and not critical(name), "apt_action_drift")
        row = wanted[name]
        require((old, new, arch) == (row["old"], row["new"], row["architecture"])
                and direction == "<" and oldarch in ("-", arch) and oldmulti in ("none", "no", "same", "foreign", "allowed")
                and multi in ("none", "no", "same", "foreign", "allowed"), "apt_action_drift")
        kind = "configure" if action == "**CONFIGURE**" else "unpack"
        require(action == "**CONFIGURE**" or (action.startswith("/var/cache/apt/archives/") and action.endswith(".deb")
                and ".." not in action.split("/")), "apt_action_drift")
        require(name not in actions[kind], "apt_action_drift"); actions[kind].add(name)
    require(all(names == set(wanted) for names in actions.values()), "apt_action_drift")
    return {name: len(value) for name, value in actions.items()}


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


def relay_socket(uid):
    return RELAY_RUN + "/claudlobby-owner-" + str(uid) + ".sock"


def relay_units(uid, account, home):
    # One pure source for both unit files: name to exact text.
    require(type(uid) is int and uid > 0 and type(account) is str and type(home) is str
            and home.startswith("/") and RELAY_SAFE.fullmatch(account) and RELAY_SAFE.fullmatch(home),
            "relay_path_unsupported")
    stem = "claudlobby-owner-relay-" + str(uid)
    sock = stem + ".socket"
    return {sock: "[Socket]\nListenStream=" + relay_socket(uid) + "\nSocketUser=root\nSocketGroup=root\n"
                  "SocketMode=0600\nDirectoryMode=0755\nAccept=no\nRemoveOnStop=yes\n\n"
                  "[Install]\nWantedBy=sockets.target\n",
            stem + ".service": "[Unit]\nRequires=" + sock + "\nAfter=" + sock + "\n\n[Service]\nUser=" + account
                  + "\nExecStart=" + RELAY_PROXY + " " + home + RELAY_TAIL + "\nNoNewPrivileges=yes\n"
                  "RestrictAddressFamilies=AF_UNIX\nPrivateNetwork=yes\nCapabilityBoundingSet=\n"}


def relay_expected(uid, account, home):
    # What the manager must report for the loaded units, beyond their files:
    # the account the relay runs as, its limits and target, and the socket.
    stem = "claudlobby-owner-relay-" + str(uid)
    return {stem + ".socket": {"Listen": relay_socket(uid) + " (Stream)", "SocketUser": "root", "SocketGroup": "root",
                               "SocketMode": "0600", "DirectoryMode": "0755", "Accept": "no", "RemoveOnStop": "yes"},
            stem + ".service": {"User": account, "Group": "", "DynamicUser": "no", "NoNewPrivileges": "yes",
                                "RestrictAddressFamilies": "AF_UNIX", "PrivateNetwork": "yes", "CapabilityBoundingSet": "",
                                "ExecStart": "{ path=" + RELAY_PROXY + " ; argv[]=" + RELAY_PROXY + " " + home + RELAY_TAIL + " ;"}}


def relay_proxy():
    info = lstat(RELAY_PROXY)
    require(info is not None, "relay_proxy_missing")
    trusted_parents(Path(RELAY_PROXY))
    require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and info.st_mode & 0o111
            and not info.st_mode & 0o022, "relay_proxy_missing")


def relay_leftover(path):
    # relay_install links a temporary file to the unit's name, then removes the
    # temporary name. A run stopped between the two leaves the unit file with a
    # second link under that temporary name. Returns that name when it is the
    # file's only other link, else None.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 2:
        return None
    found = []
    for entry in RELAY_DIR.iterdir():
        if RELAY_TEMPORARY.fullmatch(entry.name):
            try:
                other = entry.lstat()
            except FileNotFoundError:
                continue  # gone since the listing; never read as the unit file's absence
            if (other.st_dev, other.st_ino) == (info.st_dev, info.st_ino):
                found.append(entry)
    return found[0] if len(found) == 1 else None


def relay_state(uid, account, home):
    # present: both files exactly ours; install: both absent; partial: some
    # exactly ours and the rest absent, as an install stopped before its reload
    # leaves them, or a file of ours still linked from the temporary name of a
    # run stopped just after writing it. Anything else is relay_custom.
    found = []
    for name, text in relay_units(uid, account, home).items():
        path = RELAY_DIR / name
        trusted_parents(path)
        try:
            leftover = relay_leftover(path)
            raw = read_file(path, mode=0o644, links=1 if leftover is None else 2)
        except FileNotFoundError:
            found.append("absent"); continue
        except (OSError, Refusal):
            raise Refusal("relay_custom") from None
        require(raw == text.encode("ascii"), "relay_custom")
        found.append("ours" if leftover is None else "leftover")
    return ("present" if set(found) == {"ours"} else "install" if set(found) == {"absent"} else "partial")


def relay_plan(selection):
    relay_proxy()
    units = relay_units(selection["uid"], selection["account"], selection["home"])
    return {"units": {name: hashlib.sha256(text.encode("ascii")).hexdigest() for name, text in units.items()},
            "state": relay_state(selection["uid"], selection["account"], selection["home"])}


def relay_loaded(uid, account, home):
    # The manager loaded what the files say: both units from their own files,
    # with no drop-ins and no reload pending, reporting the expected account,
    # limits, target and socket. Returns the socket unit, or None.
    units = {}
    for name, expected in relay_expected(uid, account, home).items():
        unit = units[name] = relay_unit(name, tuple(expected))
        if (unit.get("LoadState") != "loaded" or unit.get("FragmentPath") != str(RELAY_DIR / name)
                or unit.get("DropInPaths", "") != "" or unit.get("NeedDaemonReload") != "no"):
            return None
        for key, value in expected.items():
            seen = unit.get(key, "")
            if not (seen.startswith(value) if key == "ExecStart" else seen == value):
                return None
    return units["claudlobby-owner-relay-" + str(uid) + ".socket"]


def relay_running(uid, account, home):
    # Loaded as written; the socket unit is enabled and active, and its socket
    # is root-owned, mode 0600.
    try:
        unit = relay_loaded(uid, account, home)
        if unit is None or unit.get("ActiveState") != "active" or unit.get("UnitFileState") != "enabled":
            return False
        path = relay_socket(uid)
        trusted_parents(Path(path))
        info = lstat(path)
        return (info is not None and stat.S_ISSOCK(info.st_mode) and info.st_uid == OWNER and info.st_gid == 0
                and stat.S_IMODE(info.st_mode) == 0o600)
    except (OSError, Refusal):
        return False


def relay_ready(uid, account, home):
    relay_proxy()
    require(relay_state(uid, account, home) == "present" and relay_running(uid, account, home), "relay_unavailable")


def relay_install(uid, account, home):
    for name, text in relay_units(uid, account, home).items():
        path = RELAY_DIR / name
        trusted_parents(path)
        leftover = relay_leftover(path)
        if leftover is not None:
            # The second name a stopped run left on a file of ours (relay_state
            # checked it); the unit file itself stays.
            os.unlink(leftover)
            sync_relay_directory()
        if os.path.lexists(path):
            continue  # exactly ours (relay_state checked it, and checks again after)
        fd, temporary = tempfile.mkstemp(prefix=".claudlobby-", dir=RELAY_DIR)
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as stream:
                stream.write(text.encode("ascii")); stream.flush(); os.fsync(stream.fileno())
            try:
                os.link(temporary, path)  # refuses a target that appeared meanwhile
            except FileExistsError:
                raise Refusal("relay_custom") from None
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        sync_relay_directory()


def sync_relay_directory():
    dirfd = os.open(RELAY_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def relay_activate(selection, planned):
    uid, account, home = selection["uid"], selection["account"], selection["home"]
    require(relay_state(uid, account, home) == planned, "relay_custom")
    socket_unit = "claudlobby-owner-relay-" + str(uid) + ".socket"
    if planned != "present":
        # install, or partial: write only the missing files.
        relay_install(uid, account, home)
        require(relay_state(uid, account, home) == "present", "relay_custom")
    if planned != "present" or not relay_running(uid, account, home):
        # Reload before enabling, also for files an interrupted run wrote but
        # the manager never read.
        require(native([SYSTEMCTL, "daemon-reload"], effect=True) == 0, "relay_failed")
        # A drop-in or another fragment is never enabled.
        require(relay_loaded(uid, account, home) is not None, "relay_custom")
        # Link the socket into sockets.target without starting it. systemd then
        # reports every unit as needing a reload, so reload and check again,
        # and start only what that check saw: start never reloads.
        try:
            require(native([SYSTEMCTL, "enable", "--no-reload", socket_unit], effect=True) == 0, "relay_failed")
            require(native([SYSTEMCTL, "daemon-reload"], effect=True) == 0, "relay_failed")
            require(relay_loaded(uid, account, home) is not None, "relay_custom")
        except Exception:
            # Not proved as first checked, whatever the reason: remove the link,
            # so the next boot does not start it.
            try:
                require(native([SYSTEMCTL, "disable", "--no-reload", socket_unit], effect=True) == 0, "relay_left_enabled")
            except Exception:
                raise Refusal("relay_left_enabled") from None
            raise
        require(native([SYSTEMCTL, "start", socket_unit], effect=True) == 0, "relay_failed")
    require(relay_running(uid, account, home), "relay_postcondition_unproved")


def lookup(function, key):
    try:
        return function(key)
    except KeyError:
        return None


def lstat(path):
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def read_root(name, limit=65536, child=""):
    # One fixed root file, or a child listed in a fixed root folder, at most
    # limit + 1 bytes so callers see oversize; None when it is absent. Never
    # follows a link.
    path = Path(PATHS[name], child)
    trusted_parents(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and not info.st_mode & 0o022, "unsafe_file")
        raw = b""
        while len(raw) <= limit:
            part = os.read(fd, limit + 1 - len(raw))
            if not part:
                break
            raw += part
        return raw
    finally:
        os.close(fd)


def next_uid(passwd, group):
    # The readiness probe next-uid rule, byte for byte, held to it by
    # tests/fixtures/next-uid-rule.json: lines split on newline only; passwd
    # fields 3 and 4 and group field 3 count when they are 1-10 ASCII digits;
    # each file is at most 64 KiB and 512 lines. 1 + the highest id from 1000
    # to 59999, at least 1000; None past 59999. Unreadable refuses.
    highest = 999
    for raw, indexes in ((passwd, (2, 3)), (group, (2,))):
        require(raw is not None, "team_uid_changed")
        lines = raw.split(b"\n")
        if lines[-1] == b"":
            lines.pop()
        require(len(raw) <= 65536 and len(lines) <= 512, "team_uid_changed")
        for line in lines:
            fields = line.split(b":")
            for index in indexes:
                if index < len(fields) and re.fullmatch(rb"[0-9]+", fields[index]):
                    require(len(fields[index]) <= 10, "team_uid_changed")
                    value = int(fields[index].lstrip(b"0") or b"0")
                    if 1000 <= value <= 59999:
                        highest = max(highest, value)
    return highest + 1 if highest < 59999 else None


def directory_service():
    # Accounts, passwords, groups and sudo rules come from local files only.
    # Read as glibc 2.39 does: # is no comment, a name ends at a colon or a
    # space, and names are exact (sudo alone reads its line in any case).
    # Every line for these must parse and list only files or systemd, with no
    # [action]; a later line replaces an earlier one, so this holds whichever
    # wins.
    raw = read_root("nsswitch")
    require(raw is not None and len(raw) <= 65536, "team_directory_service")
    seen, names = set(), (b"passwd", b"group", b"shadow", b"gshadow", b"initgroups", b"sudoers")
    for line in raw.split(b"\n"):
        text = line.strip()
        text = text.lower() if text.lower().startswith(b"sudoers") else text
        if text.startswith(names):
            entry = re.fullmatch(rb"([a-z]+)[\s:]+(.*)", text)
            require(entry and entry[1] in names and entry[2] and set(entry[2].split()) <= {b"files", b"systemd"},
                    "team_directory_service")
            seen.add(entry[1])
    require(seen >= {b"group", b"passwd"}, "team_directory_service")


def subordinate(uid):
    # A subuid or subgid line for the team or its id, or a range holding it.
    for name in ("subuid", "subgid"):
        raw = read_root(name)
        if raw is None:
            continue
        if len(raw) > 65536:
            return True
        for line in raw.split(b"\n"):
            fields = line.split(b":")
            if fields[0] in (TEAM.encode(), str(uid).encode()):
                return True
            if (len(fields) == 3 and all(re.fullmatch(rb"[0-9]{1,10}", field) for field in fields[1:])
                    and int(fields[1]) <= uid < int(fields[1]) + int(fields[2])):
                return True
    return False


def running(uid):
    # Any process with this id as a real, effective, saved or file uid or gid.
    wanted = str(uid).encode()
    for pid in os.listdir(PATHS["proc"]):
        if not re.fullmatch(r"[0-9]+", pid):
            continue
        try:
            with open(os.path.join(PATHS["proc"], pid, "status"), "rb") as stream:
                text = stream.read(65536)
        except OSError:
            continue  # it exited
        if any(line.split()[:1] in ([b"Uid:"], [b"Gid:"]) and wanted in line.split()[1:] for line in text.split(b"\n")):
            return True
    return False


def team_lines(name):
    # The lines of a shadow file whose first field is the team, split on
    # colons; [] when the file is absent, None past LIMIT.
    raw = read_root(name, LIMIT)
    if raw is None or len(raw) <= LIMIT:
        return [f for f in (line.split(b":") for line in (raw or b"").split(b"\n")) if f[0] == TEAM.encode()]


def sudo_rules(code):
    # A heuristic: no line sudo reads names the team as a word, in any case,
    # comments included (to sudo, # before digits is a uid), with continued
    # lines joined, once its \xHH and \ escapes are undone. Aliases, groups,
    # #uid forms or sudo.conf can still hide it, so the live run also checks
    # sudo -l -U claudlobby.
    # Every include must be /etc/sudoers.d, whose files are read as sudo picks
    # them (no name ending in ~ or holding a dot), at most 64 of 64 KiB.
    try:
        names = sorted(n for n in os.listdir(PATHS["sudoers.d"]) if not n.endswith("~") and "." not in n)
    except FileNotFoundError:
        names = []
    require(len(names) <= 64, code)
    for name, child in [("sudoers", "")] + [("sudoers.d", n) for n in names]:
        raw = read_root(name, child=child) or b""
        # No NUL (sudo ends a line there), no last \ (sudo carries it into the
        # next file), and any include line exactly the one allowed.
        require(len(raw) <= 65536 and b"\0" not in raw and not re.search(rb"\\\s*\Z", raw), code)
        for line in raw.split(b"\n"):
            include = re.match(rb"[\s!]*@include|\s*#include(?:dir)?\s", line)
            require(not include or re.fullmatch(rb"\s*[#@]include(?:dir)?\s+/etc/sudoers\.d\s*", line), code)
        text = raw + b"\n" + re.sub(rb"\\[ \t]*\r?\n[ \t]*", b"", raw)
        text = re.sub(rb"\\x([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), text).replace(b"\\", b"")
        require(not re.search(rb"\bclaudlobby\b", text, re.I), code)


def team_policy():
    # A present team account is used only as useradd below makes it.
    directory_service()
    account = pwd.getpwnam(TEAM)
    uid, gid = account.pw_uid, account.pw_gid
    users = pwd.getpwall()
    require(1000 <= uid <= 59999 and [p.pw_name for p in users if p.pw_uid == uid or p.pw_name == TEAM] == [TEAM], "team_account_uid")
    group = lookup(grp.getgrgid, gid)
    require(gid == uid and group is not None and group.gr_name == TEAM and not group.gr_mem
            and [p.pw_name for p in users if p.pw_gid == gid] == [TEAM]
            and [g.gr_name for g in grp.getgrall() if g.gr_gid == gid or g.gr_name == TEAM] == [TEAM]
            and set(os.getgrouplist(TEAM, gid)) == {gid}, "team_account_group")
    # Its gshadow line names no administrator or member and holds no hash. A
    # missing line conforms: newgrp then uses the /etc/group field, held here
    # to x, empty or a lock, none of which any password matches.
    lines = team_lines("gshadow")
    require(lines is not None and len(lines) <= 1 and re.fullmatch(r"x|[!*]*", group.gr_passwd)
            and all(len(f) == 4 and re.fullmatch(rb"[!*]*", f[1]) and f[2] == f[3] == b"" for f in lines), "team_account_group")
    require(account.pw_shell == "/bin/bash", "team_account_shell")
    trusted_parents(Path(PATHS["home"]))
    home, mail = lstat(PATHS["home"]), lstat(PATHS["mail"])
    require(account.pw_dir == TEAM_HOME and home is not None and stat.S_ISDIR(home.st_mode) and home.st_uid == uid
            and not home.st_mode & 0o077 and (mail is None or stat.S_ISREG(mail.st_mode) and mail.st_uid == uid
            and mail.st_size == 0 and mail.st_nlink == 1), "team_account_home")
    lines = team_lines("shadow")
    require(lines and len(lines) == 1 and len(lines[0]) == 9
            and account.pw_passwd == "x" and re.fullmatch(rb"[!*]+", lines[0][1]), "team_account_password")
    # No forced change (a last change of 0 by value: only empty or digits
    # above 0 pass), no maximum age, no inactivity limit, no expiry.
    require(re.fullmatch(rb"(0*[1-9][0-9]*)?", lines[0][2]) and all(lines[0][i] in (b"", b"-1") for i in (4, 6, 7)), "team_account_expiry")
    require(not subordinate(uid), "team_account_ids")
    sudo_rules("team_account_sudo")


def team_plan(uid, api):
    # The team account is absent: plan it with the id the check offered,
    # which must be the next id this leaf computes, and free everywhere.
    directory_service()
    require(lookup(grp.getgrnam, TEAM) is None and team_lines("gshadow") == [], "team_leftovers")
    trusted_parents(Path(PATHS["home"]))
    require(lstat(PATHS["home"]) is None, "team_home_exists")
    require(uid == next_uid(read_root("passwd"), read_root("group"))
            and lookup(pwd.getpwuid, uid) is None and lookup(grp.getgrgid, uid) is None, "team_uid_changed")
    require(not subordinate(uid) and lstat(PATHS["mail"]) is None, "team_leftovers")
    sudo_rules("team_leftovers")
    require(not running(uid) and unit_state("user@" + str(uid) + ".service").get("ActiveState") in ("inactive", "failed")
            and lstat(os.path.join(PATHS["run"], str(uid))) is None, "team_uid_unavailable")
    # Never made beside another setup that already holds port 443.
    _, served = api_get(api, "serve-config")
    served = {} if served is None else served
    require(type(served) is dict and all(type(served.get(key) or {}) is dict for key in ("TCP", "Web")), "unknown_serve_schema")
    require("443" not in (served.get("TCP") or {}) and not any(key.endswith(":443") for key in served.get("Web") or {}), "occupied_443")


def team_block(selection, kind, api):
    # The proposal login block: exactly these six keys (settled at W1 review).
    present = lookup(pwd.getpwnam, TEAM) is not None
    if present:
        team_policy()
    else:
        require(kind != "ingress", "account_changed")
        if kind == "system":
            team_plan(selection["uid"], api)
    return {"account": TEAM, "uid": selection["uid"], "gid": selection["gid"], "home": TEAM_HOME,
            "shell": "/bin/bash", "state": "present" if present else "create"}


def team_state():
    try:
        if lookup(pwd.getpwnam, TEAM) is None:
            return "absent"
        team_policy()
        return "conforming"
    except Exception:
        return "unexpected"


def trial_config(selection, dns):
    """Read only the fixed private config through no-follow descriptors."""
    home = Path(selection["home"])
    trusted_parents(home)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(home, flags)
    try:
        for name in CONFIG_RELATIVE.parts[:-1]:
            info = os.fstat(directory)
            require(info.st_uid == selection["uid"] and not info.st_mode & 0o022, "trial_config_refused")
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory); directory = child
        info = os.fstat(directory)
        require(info.st_uid == selection["uid"] and not info.st_mode & 0o022, "trial_config_refused")
        fd = os.open(CONFIG_RELATIVE.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == selection["uid"]
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1 and info.st_size <= 8192,
                    "trial_config_refused")
            raw = stream.read(8193)
        config = decode(raw)
        common = {"issuer", "subject", "workspace_id", "operational_origin", "entry_origin", "connector_socket"}
        attachment = type(config) is dict and set(config) == common | {
            "attachment_id", "attachment_generation", "previous_attachment_generation"}
        target = type(config) is dict and set(config) == common | {
            "reference_id", "revision", "private_origin", "host_uid", "binding_generation"}
        require(len(raw) <= 8192 and (attachment or target and config["private_origin"] == "https://" + dns)
                and config["entry_origin"] == "https://" + dns + ":8443"
                and config["connector_socket"] == f"/run/{CONNECTOR}/tailscaled.sock", "trial_config_refused")
        origin = config["operational_origin"]
        require(type(origin) is str and re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[1-9][0-9]{0,4})?", origin),
                "trial_config_refused")
        return hashlib.sha256(raw).hexdigest(), origin, attachment
    finally:
        os.close(directory)


def trial_entry_responds(selection, proposal):
    """Test the existing no-data preflight on the current verified unit process."""
    config_digest, origin, attachment = trial_config(selection, proposal["binding"]["dns"])
    if config_digest != proposal["config_sha256"]:
        return False
    name = ENTRY + ".service"
    try:
        observed = unit_state(name, timeout=0.5)
    except subprocess.TimeoutExpired:
        return False
    pid = observed.get("MainPID", "")
    invocation = observed.get("InvocationID", "")
    if (observed.get("ActiveState") != "active" or not re.fullmatch(r"[1-9][0-9]*", pid)
            or not re.fullmatch(r"[0-9a-f]{32}", invocation)):
        return False
    connection = http.client.HTTPConnection("localhost", timeout=0.25)
    try:
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.settimeout(0.25)
        connection.sock.connect(str(ENTRY_SOCKET))
        peer = connection.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        actual_pid, uid, _gid = struct.unpack("3i", peer)
        if (actual_pid, uid) != (int(pid), selection["uid"]):
            return False
        if attachment:
            connection.request("POST", "/api/workspace-entry/enrollment", body=b"", headers={
                "Host": proposal["binding"]["dns"] + ":8443"})
            response = connection.getresponse()
            if (response.status != 403 or response.getheader("Cache-Control") != "private, no-store"
                    or response.read(65) != b'{"state":"denied"}'):
                return False
        else:
            connection.request("OPTIONS", "/api/owner/connected/challenge", headers={
                "Host": proposal["binding"]["dns"] + ":8443",
                "Origin": origin, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-claudlobby-owner,x-claudlobby-workspace-access",
            })
            response = connection.getresponse()
            if response.status != 204 or response.getheader("Access-Control-Allow-Origin") != origin:
                return False
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()
    try:
        current = unit_state(name, timeout=0.5)
    except subprocess.TimeoutExpired:
        return False
    return all(current.get(field) == observed.get(field) for field in ("ActiveState", "MainPID", "InvocationID"))


def wait_trial_entry(selection, proposal):
    deadline = time.monotonic() + 5
    while True:
        if trial_entry_responds(selection, proposal):
            return
        if time.monotonic() >= deadline:
            raise Refusal("trial_entry_not_ready")
        time.sleep(0.1)


def trial_disclosure(phase):
    return {
        "connector": "Start the dedicated unprivileged workspace connector. The account must approve its separate Tailscale login.",
        "entry": "Start or restart only the dedicated read-entry listener using the saved owner configuration.",
        "remove": "Stop and remove the two dedicated trial services after public forwarding has stopped. Retain connector state.",
    }[phase]


def require_trial_unpublished(api):
    # A separate publication action may own ingress. Local teardown cannot
    # claim authority to remove it, or anything else listening on this port.
    _, snapshot = api_get(api, "serve-config")
    if snapshot is None:
        return
    serve_schema(snapshot)
    require("8443" not in (snapshot.get("TCP") or {}) and
            not any(key.endswith(":8443") for field in ("Web", "AllowFunnel") for key in (snapshot.get(field) or {})),
            "trial_publication_active")


def inspect_trial(kind, selection, api):
    bound = binding(selection, api)
    phase = TRIAL_PHASES[kind]
    try:
        units = inspect_units(selection, trusted_parents=trusted_parents, read_file=read_file, inspect_unit=unit_state)
        unit_digests = {name: hashlib.sha256(raw).hexdigest() for name, raw in unit_plan(selection).items()}
    except TrialUnitsRefused as exc:
        raise Refusal(str(exc)) from None
    result = {"kind": kind, "binding": bound, "units": units, "unit_digests": unit_digests,
              "disclosure": trial_disclosure(phase)}
    if phase != "connector":
        require_trial_unpublished(api)
    if phase == "entry":
        require(units[CONNECTOR + ".service"] and unit_state(CONNECTOR + ".service").get("ActiveState") == "active",
                "trial_connector_not_running")
        try:
            result["config_sha256"], _, _ = trial_config(selection, bound["dns"])
        except (OSError, ValueError):
            raise Refusal("trial_config_refused") from None
    return result


def trial_control(action, *args):
    names = {CONNECTOR + ".service", ENTRY + ".service"}
    require((action == "daemon-reload" and not args) or
            (action in ("enable", "disable") and len(args) == 2 and args[0] == "--now" and args[1] in names) or
            (action == "restart" and args == (ENTRY + ".service",)), "invalid_trial_phase")
    # Wait on the manager's job in the admitted worker. Unit start/stop are
    # themselves bounded, and no new approval can bypass an active worker.
    require(native([SYSTEMCTL, action, *args], effect=True) == 0, "trial_manager_effect_failed")


def inspect_plan(kind, selection, api, approved=None):
    if kind in TRIAL_PHASES:
        return inspect_trial(kind, selection, api)
    team = selection["account"] == TEAM
    bound = binding(selection, api, True) if team else binding(selection, api)
    if kind in PUBLICATION_KINDS:
        try:
            return publication_plan(kind, selection, bound)
        except (PublicationRefused, publication_preflight.PreflightRefused) as exc:
            raise Refusal(str(exc)) from None
    login = team_block(selection, kind, api) if team else None
    if kind == "ingress":
        etag, before = api_get(api, "serve-config")
        require(type(etag) is str and 0 < len(etag) <= 256 and "\r" not in etag and "\n" not in etag, "missing_etag")
        relay_ready(selection["uid"], selection["account"], selection["home"])
        after = ingress_after(before, bound["dns"], selection["home"], selection["uid"])
        return {"kind": kind, "binding": bound, "before": before, "etag": etag,
                "after": after, "no_op": before == after,
                "disclosure": "One native Serve CAS publishes the root-owned relay socket. The relay reaches the listener of the selected user as that user. Config ETag CAS is atomic; native profile selection is checked before/after, not jointly atomic. The selected administrator must keep the native profile stable during setup. Browser reachability and native principal are unproved."}
    manager = manager_plan(selection)
    if kind == "index-refresh":
        package_health()
        return {"kind": kind, "binding": bound, "manager": manager, "apt": apt_configuration(),
                "disclosure": "Explicit apt-get update changes package indices and executes configured apt update hooks. It does not install packages."}
    DROPPED.clear()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        beside = None if approved else pool.submit(page_browser_look)
        packages = package_plan()
    plan = {"kind": kind, "binding": bound, "packages": packages, "manager": manager,
            "relay": relay_plan(selection), "disclosure": DISCLOSURE}
    if team:
        plan.update(login=login, disclosure=DISCLOSURE + " " + TEAM_DISCLOSURE)
    # Once approved it is fetched as approved or not at all: a newer library is no reason to refuse the card.
    plan["page_browser"] = approved.get("page_browser") if approved else page_browser_plan(packages, beside)
    plan["disclosure"] += (" " + RELAY_DISCLOSURE + " " + (PAGE_BROWSER_DISCLOSURE if plan["page_browser"] else PAGE_BROWSER_NONE_DISCLOSURE)
                           + " " + SETTLED_DISCLOSURE)
    if DROPPED:
        plan["disclosure"] = plan["disclosure"].replace(GH_LINE, GH_DROPPED_LINE)
    elif "gh" not in plan["packages"]["seeds"]:
        plan["disclosure"] = plan["disclosure"].replace(GH_LINE, GH_PRESENT_LINE)
    return plan


def package_activity(since):
    # When apt last changed a file it writes as it works: a time, never a name or text.
    # A finished download carries its server's date, so only times within this run count.
    now, seen = time.time(), None
    for root in APT_ACTIVITY:
        try:
            info = os.lstat(root)  # a link in a listed place is never followed
            paths = [root, *(entry.path for entry in itertools.islice(os.scandir(root), 512))] if stat.S_ISDIR(info.st_mode) else [root]
        except OSError:
            continue
        for path in paths:
            info = lstat(path)
            if info is not None and since <= info.st_mtime <= now:
                seen = max(seen or 0, int(info.st_mtime))
    return seen


def observe(record, api):
    if record["proposal"]["kind"] in PUBLICATION_KINDS:
        return observe_publication(record, api)
    result = {"receipt_state": record["state"], "never_replay": record["state"] != "planned"}
    if record["state"] == "planned":
        return result
    if record["proposal"]["kind"] == "ingress":
        result["causality"] = "not_proved_by_status"
        if "reconciled" in record:
            result["reconciled"] = record["reconciled"]
        try:
            current = binding(record["selection"], api)
            result["context_continuity_observed"] = continuity(current) == continuity(record["proposal"]["binding"])
        except Exception:
            result["context_continuity_observed"] = "unknown"
        try:
            _, after = api_get(api, "serve-config")
            result["postcondition_observed"] = after == record["proposal"]["after"]
        except Exception:
            result["postcondition_observed"] = "unknown"
        return result
    result["state"] = record["state"] if record["state"] in TERMINAL else "unknown"
    try:
        unit = unit_state(unit_name(record["request_id"])); result["native_unit"] = unit
        result["same_boot"] = boot_id() == record["dispatch"]["boot_id"]
        if record["state"] not in TERMINAL:
            if result["same_boot"] and unit.get("ActiveState") in ("active", "activating"):
                invocation = record.get("invocation_id")
                result["state"] = "running" if invocation and invocation == unit.get("InvocationID") else "unknown"
    except Exception:
        result["native_unit_unavailable"] = True
    if record["proposal"]["kind"] in TRIAL_PHASES:
        try:
            current = binding(record["selection"], api)
            result["context_continuity_observed"] = continuity(current) == continuity(record["proposal"]["binding"])
            if result["context_continuity_observed"]:
                units = {name: unit_state(name).get("ActiveState") == "active"
                         for name in unit_plan(record["selection"])}
                if record["proposal"]["kind"] == "workspace-entry-start":
                    units[ENTRY + ".service"] = trial_entry_responds(record["selection"], record["proposal"])
                result["trial_units"] = units
        except Exception:
            result["trial_units_unavailable"] = True
        return result
    if result["state"] == "running":
        result["package_health"] = "in_progress"
        try:
            seen = package_activity(record["dispatch"]["submitted_at"])
            if seen is not None:
                result["last_activity_at"] = seen
        except Exception:
            pass  # only a hint: the answer stands without it
    else:
        try:
            package_health(); result["package_health"] = "clean"
        except Exception:
            result["package_health"] = "unknown"
    if "login" in record["proposal"]:
        result["team_account"] = team_state()  # conforming, absent or unexpected
    return result


def continuity(value):
    # Account, node, profile, DNS name and machine: what a daemon restart, an
    # automatic Tailscale update among them, leaves as it was. Status and reconcile
    # both compare this; binding() itself still enforces the account, node key and
    # profile, and admits only a qualified release.
    return ({key: item for key, item in value.items() if key not in ("daemon", "version")}
            if type(value) is dict else value)


def reconcile(record, api):
    # An uncertain ingress request was sent at most once, under this lock, and
    # is never sent again; tailscaled keeps no request after its connection
    # closes. So once its exact postcondition is observed on the same account,
    # node and profile, nothing of it is left to happen. Record that once,
    # under the store lock, so a later route change (such as moving to the
    # relay) cannot make every new request refuse. The request, its state and
    # its unknown causality are kept, and nothing is replayed.
    try:
        same = continuity(binding(record["selection"], api)) == continuity(record["proposal"]["binding"])
        _, current = api_get(api, "serve-config")
    except Exception:
        raise Refusal("prior_operation_uncertain") from None
    require(same and current == record["proposal"]["after"], "prior_operation_uncertain")
    record["reconciled"] = {"observed_at": int(time.time()), "postcondition_digest": digest(current),
                            "causality": "not_proved_by_status"}
    save(record)


def from_another_boot(record):
    # Only a well-formed id that differs proves a restart since the record was sent.
    sent = (record.get("dispatch") or {}).get("boot_id")
    return valid_uuid(sent) and sent != boot_id()


def no_pending(api=None, *, stop_selection=None):
    remnants = 0
    for path in STORE.iterdir():
        name = path.name
        if re.fullmatch(r"\.write-[a-z0-9_]{8}", name):
            remnants += 1
            require(remnants <= 16, "foreign_store_content")
            read_file(path)  # validate private bounded staging file, preserve it
            continue
        require(name == "transition.lock" or re.fullmatch(r"bundle-[0-9a-f]{64}\.sh", name)
                or name.endswith(".json") and valid_uuid(name[:-5]), "foreign_store_content")
        if not name.endswith(".json"):
            continue
        record = load(name[:-5])
        if record["state"] == "planned":
            continue
        if (record["proposal"]["kind"] == "workspace-entry-unpublish" and record["proposal"].get("no_op") is True
                and record["state"] == "completed" and record.get("effect") == "none_workspace_publication_absent"):
            continue
        if (stop_selection and record["proposal"]["kind"] == "workspace-entry-publish"
                and all(record["selection"].get(k) == v for k, v in stop_selection.items())):
            continue
        if record["proposal"]["kind"] == "ingress":
            if record["state"] not in TERMINAL and "reconciled" not in record:
                try:
                    reconcile(record, api)
                except Refusal:
                    # A restart ended both ends of that one request, so nothing of it is left to happen.
                    if not from_another_boot(record):
                        raise
            continue
        require("dispatch" in record, "prior_operation_uncertain")
        unit = unit_state(unit_name(record["request_id"]))
        same_boot = not from_another_boot(record)
        loaded_inactive = unit.get("LoadState") == "loaded" and unit.get("ActiveState") in ("inactive", "failed") and unit.get("MainPID") == "0"
        # Completed native units may be collected on this boot. Only a retained
        # terminal result permits same-boot absence; uncertain dispatch does not.
        # A worker marks itself running under the lock held here, so with its unit gone it is over.
        absent_admitted = (record["state"] in TERMINAL or record["state"] == "running" or not same_boot) and unit.get("LoadState") == "not-found" and unit.get("ActiveState") == "inactive" and unit.get("MainPID") == "0"
        require(loaded_inactive or absent_admitted, "prior_operation_not_inactive")
        if record["proposal"]["kind"] not in TRIAL_PHASES and record["proposal"]["kind"] not in PUBLICATION_KINDS:
            package_health()  # a new ingress UUID cannot bypass dirty prior packages


def prune():
    # Receipt hygiene before a new record is saved: remove planned receipts
    # past their expiry, which can never be applied. Every other state stays.
    # load reads through the store checks and never follows a link.
    for path in STORE.iterdir():
        if path.name.endswith(".json") and valid_uuid(path.name[:-5]):
            record = load(path.name[:-5])
            if record["state"] == "planned" and type(record.get("expires_at")) is int and time.time() > record["expires_at"]:
                os.unlink(path)


def public_receipt(record):
    if record["proposal"]["kind"] in PUBLICATION_KINDS:
        return {key: value for key, value in record.items() if key not in ("publication", "publication_stop")}
    return record


def execute(verb, value, source, api):
    validate_request(verb, value)
    require(source.is_absolute(), "absolute_artifact_required")
    # Source identity is external to its bytes, never a self-referential pin.
    raw = verify_artifact(source, value["artifact_sha256"])
    if verb == "status" and not STORE.exists():
        return {"state": "absent", "never_replay": True}
    lock = lock_store(verb == "inspect")
    try:
        path = receipt_path(value["request_id"])
        if path.exists() or path.is_symlink():
            record = load(value["request_id"])
            matches = record["selection"] == value["selection"] if verb == "apply" else all(
                record["selection"].get(key) == item for key, item in value["selection"].items())
            require(matches and record["artifact_sha256"] == value["artifact_sha256"], "request_identity_conflict")
            if verb == "inspect":
                require(record["proposal"]["kind"] == value["kind"], "request_identity_conflict")
                return public_receipt(record)
            if verb == "status":
                return {"record": public_receipt(record), "observation": observe(record, api)}
        else:
            require(verb == "inspect", "original_receipt_absent")
            no_pending(api, stop_selection=value["selection"]) if value["kind"] == "workspace-entry-unpublish" else no_pending(api)
            selected = derive_selection(value["selection"], api)
            proposal = inspect_plan(value["kind"], selected, api)
            require(len(canonical(proposal)) <= RECORD_BUDGET - 4096, "proposal_oversize")
            artifact = artifact_path(value["artifact_sha256"])
            if artifact.exists() or artifact.is_symlink():
                verify_artifact(artifact, value["artifact_sha256"])
            else:
                write_file(artifact, raw, 0o500)
            record = {"schema_version": 1, "request_id": value["request_id"], "selection": selected,
                "artifact_sha256": value["artifact_sha256"], "proposal": proposal, "digest": digest(proposal),
                "created_at": int(time.time()), "expires_at": int(time.time()) + TTL, "state": "planned"}
            require(len(canonical(record)) <= RECORD_BUDGET, "proposal_oversize")
            prune(); save(record); return record
        require(record["digest"] == value["digest"] and value["decision"] == "approve", "proposal_conflict")
        if record["state"] != "planned":
            return {"record": public_receipt(record), "observation": observe(record, api)}
        require(time.time() <= record["expires_at"], "proposal_expired")
        no_pending(api, stop_selection=record["selection"]) if record["proposal"]["kind"] == "workspace-entry-unpublish" else no_pending(api)
        verify_artifact(artifact_path(record["artifact_sha256"]), record["artifact_sha256"])
        try:
            current = inspect_plan(record["proposal"]["kind"], record["selection"], api, record["proposal"])
        except Refusal as exc:
            # After approval, a team account refusal means the computer changed.
            require(not exc.code.startswith("team_") and (exc.code != "occupied_443"
                    or record["proposal"]["kind"] != "system"), "proposal_changed")
            raise
        require(current == record["proposal"], "proposal_changed")
        if record["proposal"].get("no_op"):
            record["state"] = "completed"
            record["effect"] = ("none_workspace_publication_absent" if record["proposal"]["kind"] == "workspace-entry-unpublish"
                                else "none_existing_exact_route")
            save(record); return record
        record["state"] = "dispatched"
        record["dispatch"] = {"boot_id": boot_id(), "submitted_at": int(time.time())}
        save(record)  # fsync intent BEFORE the first potentially effective call
        if record["proposal"]["kind"] == "ingress":
            post_attempted = False
            try:
                binding_now = binding(record["selection"], api)
                require(binding_now == record["proposal"]["binding"], "node_or_profile_changed")
                post_attempted = True
                code, _, _ = api("POST", "serve-config", record["proposal"]["after"], record["proposal"]["etag"])
                record["response_code"] = code
                if code == 412:
                    record["state"] = "conflict"
                elif code == 200:
                    after_binding = binding(record["selection"], api)
                    after_etag, after = api_get(api, "serve-config")
                    record["after_etag"] = after_etag
                    record["after_digest"] = digest(after)
                    record["state"] = "completed" if after_binding == binding_now and after == record["proposal"]["after"] else "unknown"
                else:
                    record["state"] = "unknown"
            except (OSError, Refusal, http.client.HTTPException):
                record["state"] = "unknown" if post_attempted else "failed_partial"
                record["post_attempted"] = post_attempted
            save(record); return record
        try:
            native(["/usr/bin/systemd-run", "--unit=" + unit_name(record["request_id"]), "--service-type=exec",
                "--property=Restart=no", "--property=TimeoutStartSec=infinity", (f"--property=RuntimeMaxSec={PUBLICATION_MAX_SECONDS + 30}" if record["proposal"]["kind"] == "workspace-entry-publish" else "--property=RuntimeMaxSec=infinity"),
                "--property=RemainAfterExit=no", "--property=StandardOutput=null", "--property=StandardError=null",
                "/bin/sh", str(artifact_path(record["artifact_sha256"])), "_worker", record["request_id"]])
            record["submission"] = "exec_acknowledged"
        except (OSError, Refusal, subprocess.SubprocessError):
            record["submission"] = "unknown"
        save(record); return record
    finally:
        os.close(lock)


def private_record(request_id, source):
    require(os.geteuid() == 0, "root_required")
    record = load(request_id)
    require(source == artifact_path(record["artifact_sha256"]), "private_artifact_required")
    verify_artifact(source, record["artifact_sha256"])
    return record


def private_hook(request_id, source):
    record = private_record(request_id, source)
    require(record["state"] == "running" and record["proposal"]["kind"] == "system"
            and record.get("invocation_id") == os.environ.get("INVOCATION_ID") and record["dispatch"]["boot_id"] == boot_id(), "hook_not_admitted")
    require(os.environ.get("APT_HOOK_INFO_FD") == "0", "apt_hook_fd_refused")
    raw = sys.stdin.buffer.read(LIMIT + 1)
    require(len(raw) <= LIMIT, "apt_hook_oversize")
    require(apt_configuration() == {k: record["proposal"]["packages"][k] for k in ("config_digest", "hooks")}, "apt_configuration_changed")
    verified = verify_hook(raw.decode("utf-8", "strict"), record["proposal"]["packages"]["actions"])
    lock = lock_store(blocking=True)
    try:
        current = private_record(request_id, source)
        require(current["state"] == "running" and current.get("invocation_id") == record["invocation_id"], "hook_receipt_changed")
        current["hook_verified"] = {"invocation_id": record["invocation_id"], "actions_digest": digest(record["proposal"]["packages"]["actions"]), "counts": verified}
        save(current)
    finally:
        os.close(lock)
    # A fresh whole transaction for every invocation is deliberate fail-closed.
    # Whether apt emits this whole set once is a required cold-interface gate.


def private_worker(request_id, source, api):
    lock = lock_store(blocking=True)
    try:
        record = private_record(request_id, source)
        require(record["state"] == "dispatched" and record["proposal"]["kind"] != "ingress", "worker_not_admitted")
        unit = unit_state(unit_name(request_id))
        invocation = os.environ.get("INVOCATION_ID", "")
        require(re.fullmatch(r"[0-9a-f]{32}", invocation) and unit.get("InvocationID") == invocation
                and unit.get("MainPID") == str(os.getpid()), "worker_invocation_mismatch")
        record["state"] = "running"; record["invocation_id"] = invocation; save(record)
    finally:
        os.close(lock)
    rc = None
    try:
        require(record["dispatch"]["boot_id"] == boot_id(), "worker_boot_changed")
        team = record["selection"]["account"] == TEAM
        kind = record["proposal"]["kind"]
        if kind not in TRIAL_PHASES:
            require((binding(record["selection"], api, True) if team else binding(record["selection"], api))
                    == record["proposal"]["binding"], "binding_changed")
        if kind in TRIAL_PHASES:
            if team and TRIAL_PHASES[kind] in ("connector", "entry"):
                team_policy()
            require(inspect_trial(kind, record["selection"], api) == record["proposal"], "proposal_changed")
            try:
                apply_units(record["selection"], TRIAL_PHASES[kind], trusted_parents=trusted_parents,
                            read_file=read_file, inspect_unit=unit_state, control_units=trial_control)
            except TrialUnitsRefused as exc:
                raise Refusal(str(exc)) from None
            if TRIAL_PHASES[kind] == "entry":
                wait_trial_entry(record["selection"], record["proposal"])
            rc = 0
        elif kind in PUBLICATION_KINDS:
            try:
                publication_worker(record, api)
            except (PublicationRefused, publication_preflight.PreflightRefused) as exc:
                raise Refusal(str(exc)) from None
            rc = 0
        elif kind == "index-refresh":
            require(inspect_plan("index-refresh", record["selection"], api) == record["proposal"], "proposal_changed")
            rc = native(apt_base() + ["update"], effect=True)
        else:
            unsettle(record["selection"])  # before any effect: settled only once this run completes
            packages = record["proposal"]["packages"]
            require(package_plan() == packages and manager_plan(record["selection"]) == record["proposal"]["manager"]
                    and relay_plan(record["selection"]) == record["proposal"]["relay"], "proposal_changed")
            if team:
                login = team_block(record["selection"], "system", api)
                require(login == record["proposal"].get("login"), "proposal_changed")
                if login["state"] == "create":
                    # The one account effect, once and before apt: fixed
                    # arguments, and the uid team_block just held to the
                    # next id this leaf computes from the same files.
                    rc = native(["/usr/sbin/useradd", "--uid", str(login["uid"]), "--user-group", "--create-home",
                        "--home-dir", TEAM_HOME, "--shell", "/bin/bash", "--comment", "Claudlobby team",
                        "--expiredate", "", "--inactive", "-1", "--key", "HOME_MODE=0700", "--key", "SUB_UID_COUNT=0",
                        "--key", "SUB_GID_COUNT=0", "--key", "PASS_MAX_DAYS=-1", "--", TEAM], effect=True)
                    require(rc == 0, "useradd_failed")
                    team_policy()
            if packages["actions"]:
                hook = str(source) + " _hook " + request_id
                # apt selects Tools options by executable name (first hook token).
                argv = apt_base() + ["--assume-yes", "-o", "DPkg::Options::=--force-confdef",
                    "-o", "DPkg::Options::=--force-confold", "-o", "DPkg::Pre-Install-Pkgs::=" + hook,
                    "-o", "DPkg::Tools::Options::" + str(source) + "::Version=3", "-o", "DPkg::Tools::Options::" + str(source) + "::InfoFD=0",
                    "install", "--"] + [name + "=" + next(row["new"] for row in packages["actions"] if row["package"] == name) for name in packages["seeds"]]
                rc = native(argv, effect=True)
            else:
                rc = 0
            require(rc == 0, "package_effect_failed")
            current = load(request_id)
            if packages["actions"]:
                expected_verification = {"invocation_id": record["invocation_id"], "actions_digest": digest(packages["actions"]),
                    "counts": {"unpack": len(packages["actions"]), "configure": len(packages["actions"])}}
                require(current.get("hook_verified") == expected_verification, "apt_verifier_not_observed")
                record["hook_verified"] = current["hook_verified"]
            package_health()
            require(binding(record["selection"], api) == record["proposal"]["binding"], "binding_changed")
            manager = manager_plan(record["selection"])
            require(manager == record["proposal"]["manager"], "manager_changed")
            if not manager["linger"] or any(v.get("ActiveState") != "active" for v in manager_runtime(record["selection"]).values()):
                require(native(["/usr/bin/loginctl", "enable-linger", record["selection"]["account"]], effect=True) == 0, "linger_failed")
            record["manager_observation"] = wait_manager(record["selection"], manager)
            relay_activate(record["selection"], record["proposal"]["relay"]["state"])
        require(rc == 0, "native_effect_failed")
        if kind not in TRIAL_PHASES and kind not in PUBLICATION_KINDS:
            package_health()
        record["state"] = "completed"
    except Exception as exc:
        record["state"] = "failed_partial"; record["code"] = exc.code if isinstance(exc, Refusal) else "worker_internal_failure"
    if record["state"] == "completed" and record["proposal"]["kind"] == "system":
        try:
            settle(record)
        except Exception:
            pass  # completed stands; with no note its account reads unsettled
    record["native_returncode"] = rc
    lock = lock_store(blocking=True)
    try:
        current = load(request_id)
        require(current["state"] == "running" and current.get("invocation_id") == record["invocation_id"], "worker_receipt_changed")
        # Hooks update the same retained receipt after worker admission. Merge
        # final state into current bytes so failure preserves their proof too.
        verified = current.get("hook_verified")
        current.update(record)
        if verified and verified.get("invocation_id") == record["invocation_id"]:
            current["hook_verified"] = verified
        save(current)
    finally:
        os.close(lock)
    if current["state"] == "completed" and current["proposal"].get("page_browser"):
        try:
            page_browser_start(current)
        except Exception:
            pass  # completed stands; an approval card says that it has no picture


def private_page_browser(request_id, source):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # its time is over: clear up first
    record = private_record(request_id, source)
    require(record["state"] == "completed" and record["proposal"]["kind"] == "system" and record["proposal"].get("page_browser"),
            "page_browser_not_admitted")
    for left in reversed(range(PAGE_BROWSER_TRIES)):
        try:
            return page_browser_install(record["proposal"]["page_browser"], record["proposal"]["packages"]["architecture"])
        except Exception:
            if not left:
                raise  # its word goes to the system's journal
        time.sleep(20)


def main():
    try:
        verb = sys.argv[1]; source = Path(sys.argv[2])
        require(source.is_absolute(), "absolute_artifact_required")
        if verb == "_page_browser":
            require(len(sys.argv) == 4, "invalid_request")
            private_page_browser(sys.argv[3], source)
            return 0
        if verb in ("_worker", "_hook"):
            require(len(sys.argv) == 4, "invalid_request")
            (private_worker(sys.argv[3], source, LocalAPI()) if verb == "_worker" else private_hook(sys.argv[3], source))
            return 0
        require(os.geteuid() == 0, "root_required")
        value = read_request(verb)
        result = execute(verb, value, source, LocalAPI())
        raw = canonical({"schema_version": 1, "result": result})
        require(len(raw) <= LIMIT, "result_oversize")
        sys.stdout.buffer.write(raw + b"\n"); return 0
    except (Refusal, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        code = exc.code if isinstance(exc, Refusal) else "inspection_unavailable"
        answer = {"schema_version": 1, "state": "refused", "code": code}
        if isinstance(exc, VersionRefusal):
            answer.update(exc.detail)  # found and minimum, both validated tokens
        sys.stdout.buffer.write(canonical(answer) + b"\n")
        return 4


if __name__ == "__main__":
    sys.exit(main())
