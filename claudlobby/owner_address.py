"""This computer's private address for its owner, on Linux: ``https://NAME.ts.net``, which leads to the owner service.

Tailscale Serve takes requests for the computer's own name, and passes them only to a socket that root owns. The
service's own socket belongs to the bots' account. So a socket unit of the system stands between the two, and a relay
that runs as that account and can do nothing but pass bytes on. The website's Ubuntu setup makes the same two files
and the same Serve entry (``preinstall/linux_system_payload.py``, sealed); a test holds the texts together.

Looking changes nothing and needs no rights. What needs root is done by the system's own programs through ``sudo``
(``administrator``), never by code of ours. Whatever is there that isn't exactly ours is named and left alone.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

from .standalone.supervisor_systemd import RelayManager, SYSTEMCTL as SYSTEMCTL

UNITS = Path("/etc/systemd/system")
LINGER = Path("/var/lib/systemd/linger")
LISTENERS = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
PROXY = "/usr/lib/systemd/systemd-socket-proxyd"
TAILSCALE = "/usr/bin/tailscale"
INSTALL, REMOVE, LOGINCTL = "/usr/bin/install", "/usr/bin/rm", "/usr/bin/loginctl"
SUDO, TIMEOUT, TRUE = "/usr/bin/sudo", "/usr/bin/timeout", "/usr/bin/true"
_ROOT = 0
NOBODY_THERE = 300  # seconds to wait for a person before giving up
_BETWEEN = 0.5  # seconds between two tries of an address
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C", "TERM": "dumb"}
_SAFE = re.compile(r"[A-Za-z0-9._/-]+")


class AddressRefused(Exception):
    """``str()`` is a plain sentence for the person at the terminal."""


def plain(text: str) -> str:
    """Words from elsewhere on one line, without anything that steers a terminal."""
    return "".join(one if one.isprintable() else "?" for one in " ".join(text.split()))


def trusted(path: str) -> None:
    """A program that root may run for us: root's own, and nobody else can change it or put another in its place."""
    real = Path(os.path.realpath(path))
    for step in (real, *real.parents):
        try:
            info = os.lstat(step)
        except OSError:
            raise AddressRefused(f"This computer has no {path}.") from None
        if info.st_uid != 0 or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise AddressRefused(f"{path} isn't safe to run: {step} can be changed by another account than root.")
    if not stat.S_ISREG(os.lstat(real).st_mode) or not os.access(real, os.X_OK):
        raise AddressRefused(f"{path} isn't a program.")


def _look(*argv: str, seconds: float = 10) -> str:
    """What a system program says to an ordinary account."""
    try:
        done = subprocess.run(argv, env=_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=seconds, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        raise AddressRefused(f"{Path(argv[0]).name} doesn't answer on this computer.") from None
    if done.returncode:
        raise AddressRefused(f"{Path(argv[0]).name} doesn't answer on this computer.")
    return done.stdout.decode("utf-8", "replace")


@dataclass(frozen=True)
class Relay:
    """The two units between Tailscale and ``target``, the service's own socket."""

    uid: int
    account: str
    target: Path

    def __post_init__(self):
        if (self.uid <= 0 or not _SAFE.fullmatch(self.account) or not self.target.is_absolute()
                or not _SAFE.fullmatch(str(self.target))):
            raise AddressRefused("The system can't name this folder or account in a service file: only letters, "
                                 f"digits and . _ - are possible. ({self.account}, {self.target})")

    @classmethod
    def standing(cls, uid: int, account: str) -> Relay:
        """The relay that is there, leading where its own file says: the settings may name another socket by now."""
        relay = cls(uid, account, Path("/"))
        try:
            text = (UNITS / relay.units[1]).read_text("ascii")
            target, = re.findall(rf"^ExecStart={re.escape(PROXY)} (.+)$", text, re.MULTILINE)
            return cls(uid, account, Path(target))
        except (OSError, ValueError, AddressRefused):  # no file, or none that ``missing`` takes for ours
            return relay

    @property
    def socket(self) -> str:
        return f"/run/claudlobby-owner-{self.uid}.sock"

    @property
    def manager(self) -> RelayManager:
        return RelayManager(self.uid)

    @property
    def units(self) -> tuple[str, str]:
        return self.manager.units

    def texts(self) -> dict[str, str]:
        listens, relays = self.units
        return {
            listens: f"[Socket]\nListenStream={self.socket}\nSocketUser=root\nSocketGroup=root\n"
                     "SocketMode=0600\nDirectoryMode=0755\nAccept=no\nRemoveOnStop=yes\n\n"
                     "[Install]\nWantedBy=sockets.target\n",
            relays: f"[Unit]\nRequires={listens}\nAfter={listens}\n\n[Service]\nUser={self.account}\n"
                    f"ExecStart={PROXY} {self.target}\nNoNewPrivileges=yes\n"
                    "RestrictAddressFamilies=AF_UNIX\nPrivateNetwork=yes\nCapabilityBoundingSet=\n",
        }

    def loaded_as(self) -> dict[str, dict[str, str]]:
        """What the system manager says of the two units when it has read them as written."""
        listens, relays = self.units
        return {
            listens: {"Listen": f"{self.socket} (Stream)", "SocketUser": "root", "SocketGroup": "root",
                      "SocketMode": "0600", "DirectoryMode": "0755", "Accept": "no", "RemoveOnStop": "yes"},
            relays: {"User": self.account, "Group": "", "DynamicUser": "no", "NoNewPrivileges": "yes",
                     "RestrictAddressFamilies": "AF_UNIX", "PrivateNetwork": "yes", "CapabilityBoundingSet": "",
                     "ExecStart": f"{{ path={PROXY} ; argv[]={PROXY} {self.target} ;"},
        }

    def there(self) -> list[str]:
        """The unit files that are there, whole or not."""
        return [name for name in self.units if os.path.lexists(UNITS / name)]

    def missing(self) -> list[str]:
        """The unit files that aren't there yet, or whose writing was cut off: ``install`` makes a file that only root
        can read, writes it, and opens it to all at the end."""
        names = []
        for name, text in self.texts().items():
            path = UNITS / name
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                names.append(name)
                continue
            mode = stat.S_IMODE(info.st_mode)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != _ROOT or info.st_nlink != 1
                    or mode != 0o600 and not text.encode("ascii").startswith(path.read_bytes())):
                raise AddressRefused(f"{path} is there already and isn't ours. `sudo rm {path}` removes it, if nothing needs it.")
            if mode != 0o644 or info.st_size < len(text):
                names.append(name)
        return names

    def loaded(self) -> dict[str, str] | None:
        """The socket unit as the system manager holds it, or None unless both units mean what we wrote."""
        shown = {}
        for name, wanted in self.loaded_as().items():
            asked = ",".join(("LoadState", "ActiveState", "UnitFileState", *wanted))
            says = shown[name] = dict(line.split("=", 1) for line in
                                      self.manager.show(_look, name, asked).splitlines() if "=" in line)
            if says.get("LoadState") != "loaded":
                return None
            for key, value in wanted.items():
                if not (says.get(key, "").startswith(value) if key == "ExecStart" else says.get(key, "") == value):
                    return None
        return shown[self.units[0]]

    def running(self) -> bool:
        if self.missing():
            return False
        unit = self.loaded()
        if unit is None or unit.get("ActiveState") != "active" or unit.get("UnitFileState") != "enabled":
            return False
        return self._only_root_connects()

    def _only_root_connects(self) -> bool:
        try:
            info = os.lstat(self.socket)
        except OSError:
            return False
        return (stat.S_ISSOCK(info.st_mode) and (info.st_uid, info.st_gid) == (_ROOT, _ROOT)
                and stat.S_IMODE(info.st_mode) == 0o600)


# --- What Tailscale hands on ------------------------------------------------------------------------------------------

def shared_as(relay: Relay) -> frozenset[str]:
    """The names under which Tailscale leads port 443 to the relay. More than one after the computer got another name;
    none while nothing uses the port. Any other use of the port is refused."""
    try:
        return _shared_as(json.loads(_look(TAILSCALE, "serve", "status", "--json")), relay)
    except (ValueError, TypeError, AttributeError):
        raise AddressRefused("Tailscale's list of shared addresses can't be read.") from None


def _shared_as(now: dict, relay: Relay) -> frozenset[str]:
    ours = {"Handlers": {"/": {"Proxy": "unix:" + relay.socket}}}
    if any(is_on and at.endswith(":443") for at, is_on in (now.get("AllowFunnel") or {}).items()):
        raise AddressRefused("Tailscale Funnel makes this computer's port 443 public. Turn that off first: "
                             "sudo tailscale funnel --https=443 off")
    if any("443" in (held.get("TCP") or {}) for held in (now.get("Foreground") or {}).values()):
        raise AddressRefused("A running `tailscale serve` command uses port 443. End it first.")
    port = (now.get("TCP") or {}).get("443")
    web = {at: entry for at, entry in (now.get("Web") or {}).items() if at.endswith(":443")}
    if port not in (None, {"HTTPS": True}) or any(entry != ours for entry in web.values()):
        raise AddressRefused("Something else uses this computer's port 443 on Tailscale already. "
                             "`tailscale serve status` shows it.")
    return frozenset(at.removesuffix(":443") for at in web) if port else frozenset()


def own_name() -> str | None:
    """This computer's name on Tailscale now, or None while Tailscale doesn't tell it. Refuses one that root may not run."""
    trusted(TAILSCALE)
    try:
        return json.loads(_look(TAILSCALE, "status", "--json", "--peers=false"))["Self"]["DNSName"].rstrip(".") or None
    except (AddressRefused, ValueError, KeyError, TypeError, AttributeError):
        return None


def web_server_here(addresses: list[str]) -> bool:
    """Whether a program of this computer listens on port 443 where Tailscale would take the requests away from it."""
    ours = {ipaddress.ip_address(address) for address in addresses}
    for table in LISTENERS:
        try:
            rows = table.read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            _, local, _, state = row.split()[:4]
            packed, port = local.split(":")
            if state != "0A" or int(port, 16) != 443:  # 0A: it listens
                continue
            words = (int(packed[at:at + 8], 16).to_bytes(4, sys.byteorder) for at in range(0, len(packed), 8))
            here = ipaddress.ip_address(b"".join(words))
            here = getattr(here, "ipv4_mapped", None) or here
            if here.is_unspecified or here in ours:
                return True
    return False


def lingers(account: str) -> bool:
    """Whether this account's programs keep running when nobody is signed in."""
    return (LINGER / account).exists()


# --- What needs root ---------------------------------------------------------------------------------------------------

def _sudo(*argv: str, data: str | None = None, shown: bool = False) -> tuple[int, str]:
    """Run ``sudo``, wait for its end whatever happens, and give its exit code and what the program said.

    Ctrl-C and a lost line count when the program has ended: this never goes on, or ends, beside a step of root's that
    still runs. ``sudo`` may hand Ctrl-C to the program, so a step can end halfway; each has a time limit of its own. It
    stays in this terminal's session, where ``sudo`` asks and remembers the password. Nobody there to type it: this
    command gives up, because an update waits for it.
    """
    stopped = threading.Event()
    before = {sig: signal.signal(sig, lambda *_: stopped.set()) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        process = subprocess.Popen((SUDO, *argv), env=_ENV, cwd="/",
                                   stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                                   **({} if shown else {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}))
        said, _ = process.communicate(data.encode("ascii") if data is not None else None, timeout=NOBODY_THERE)
    except OSError:
        raise AddressRefused("This computer has no `sudo`, which this needs once.") from None
    except subprocess.TimeoutExpired:
        raise AddressRefused("Nobody typed this computer's password. If this terminal doesn't show what you type, press "
                             "Enter.") from None
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    # In its own terminal the program gets Ctrl-C alone, and ``sudo`` then ends as the program did.
    if stopped.is_set() or process.returncode in (-signal.SIGINT, 128 + signal.SIGINT):
        raise KeyboardInterrupt
    return process.returncode, plain((said or b"").decode("utf-8", "replace"))


def asks_no_password() -> bool:
    """Whether this account gets root's rights without a password."""
    return _sudo("-n", "-k", TRUE)[0] == 0


def looks_for_no_password() -> bool:
    """The same look for a card (``runs_as``), which nobody waits at: it never asks, takes no signal, ends after ten
    seconds at the latest, and a computer without ``sudo`` has no rights without a password."""
    try:
        return subprocess.run((SUDO, "-n", "-k", TRUE), env=_ENV, cwd="/", stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@contextmanager
def administrator(say):
    """The computer's password, always asked anew: a person has it, a program in this account doesn't. Gives a function
    that runs one of the system's programs as root and refuses if it fails, unless it ``may_fail``."""
    def run(program: str, *arguments: str, data: str | None = None, seconds: int = 30, may_fail: bool = False) -> str:
        code, said = _sudo(TIMEOUT, str(seconds), program, *arguments, data=data)
        if code and not may_fail:
            raise AddressRefused(f"{Path(program).name} didn't work{': ' + said if said else '.'}")
        return said

    _sudo("-k")
    try:
        if _sudo("-p", "This computer's password for %p: ", TRUE, shown=True)[0]:
            raise AddressRefused("That wasn't this computer's password, or this account may not use `sudo`.")
        if _sudo("-n", TRUE)[0]:
            say("This computer asks for the password at every step, so it comes a few more times.\n")
        yield run
    finally:
        _sudo("-k")


def put_up(relay: Relay, root) -> None:
    """Write what is missing of the relay and start it. It answers nobody until ``share``."""
    for name in relay.missing():
        if os.path.lexists(UNITS / name):  # cut off while it was written
            root(REMOVE, "-f", str(UNITS / name))
        root(INSTALL, "-o", "root", "-g", "root", "-m", "0644", "-T", "/dev/stdin", str(UNITS / name),
             data=relay.texts()[name])
    relay.manager.reload(root)
    if relay.missing() or relay.loaded() is None:
        raise AddressRefused("The system read the two new service files otherwise than they were written. They weren't started.")
    relay.manager.enable(root)
    if not relay.running():
        relay.manager.disable(root)
        raise AddressRefused("The private address's service didn't start, so it was turned off again.")


def share(relay: Relay, name: str, root) -> None:
    said = root(TAILSCALE, "serve", "--bg", "--https=443", "unix:" + relay.socket, seconds=40)
    if name not in shared_as(relay):  # it can end well without having set anything
        raise AddressRefused("Tailscale didn't open the private address." + (f" It said: {said}" if said else ""))


def linger(account: str, root) -> None:
    root(LOGINCTL, "enable-linger", account)


def take_down(relay: Relay, name: str | None, root) -> None:
    """Everything of ours that is there. An entry under a name from before stays; it leads nowhere then."""
    try:
        if name is not None and name in shared_as(relay):
            root(TAILSCALE, "serve", "--https=443", "off", seconds=40)
            if name in shared_as(relay):
                raise AddressRefused(f"Tailscale didn't close https://{name}.")
    finally:  # without its relay an entry that stays leads nowhere
        _remove(relay, root)


def _remove(relay: Relay, root) -> None:
    if not relay.there():
        return
    relay.missing()  # refuses a file that isn't ours
    listens = relay.units[0]
    relay.manager.disable(root, removing=True)
    root(REMOVE, "-f", *(str(UNITS / unit) for unit in relay.units), str(UNITS / "sockets.target.wants" / listens))
    relay.manager.reload(root)
    if any(relay.manager.show(_look, unit, "ActiveState").strip() in ("ActiveState=active", "ActiveState=activating")
           for unit in relay.units):
        raise AddressRefused(f"The private address's service still runs. `sudo systemctl stop {' '.join(relay.units)}` ends it.")


# --- Whether it answers ------------------------------------------------------------------------------------------------

def service_answers(path: Path, name: str, line: bytes, *, seconds: float = 0) -> bool:
    """Whether the owner service gives ``line`` on its own socket, asked as Tailscale asks it. One that still runs under
    the name this computer had before ends itself at such a request, and its manager starts it again."""
    ends = time.monotonic() + seconds
    while True:
        connection = http.client.HTTPConnection("localhost", timeout=2)
        try:
            connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.sock.settimeout(2)
            connection.sock.connect(str(path))
            connection.request("GET", "/owner", headers={"X-Forwarded-Host": name, "X-Forwarded-Proto": "https"})
            got = connection.getresponse()
            if got.status == 200 and got.read(len(line) + 1) == line:
                return True
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        if time.monotonic() >= ends:
            return False
        time.sleep(_BETWEEN)


def answers(name: str, address: str, line: bytes, *, seconds: float = 90, port: int = 443, verify=True) -> None:
    """Return once ``https://NAME`` gives ``line``, over the network address that Tailscale gave this computer.

    By address, because a computer may not look names up through Tailscale. The certificate is checked for the name, against
    the list that browsers use. The first request makes Tailscale fetch it, so it may take most of the time given.
    """
    import httpx
    ends, seen = time.monotonic() + seconds, None
    host = f"[{address}]" if ":" in address else address
    while (left := ends - time.monotonic()) > 0:
        try:
            with httpx.Client(verify=verify, trust_env=False, timeout=min(left, 40)) as client:
                got = client.get(f"https://{host}:{port}/owner", headers={"Host": name},
                                 extensions={"sni_hostname": name})
            if got.status_code == 200 and got.content == line:
                return
            # 502 is Tailscale's own word for a service that isn't up yet.
            seen = "the owner service doesn't answer behind it" if got.status_code == 502 else "something else answers there"
        except httpx.HTTPError as exc:
            seen = ("its certificate isn't valid" if "CERTIFICATE_VERIFY_FAILED" in str(exc)
                    else "nothing answers there, or it has no certificate yet")
        time.sleep(min(_BETWEEN, max(0, ends - time.monotonic())))
    raise AddressRefused(f"https://{name} doesn't work yet: {seen or 'there was no time to ask'}.")
