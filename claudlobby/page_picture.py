"""A picture of a project's page as one exact commit has it, for the person who is asked to approve that commit.

A bot wrote the page, so it is opened as something nobody trusts:

- The browser gets no folder and no address. It asks for ``http://page.invalid/...``, and each file it asks for is
  answered here, from the git objects of that one commit. Anything else gets no answer.
- It runs in a service of its own that can open no socket at all, may use ``MEMORY_MIB`` and ends after ``SECONDS``, and
  ``_runtime_scripts/page-browser.py`` keeps it from every file but its own and the system's.
- Its own sandbox stays on. A computer where that can't start takes no picture.

The picture only shows. Nothing here reads, decides or approves a request, and a page without one says why (``NONE``).
It is no proof either: a page can tell that nobody looks at it, and show something else to a person later.

    page = choose(git_dir, commit, base)      which page of the commit, or NoPicture
    take(git_dir, commit, page, browser)      its pictures, phone and desktop
    Beside(git_dir, commit)                   the same as frames, for the approval card that is open
"""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
from queue import Empty, SimpleQueue
import re
import secrets
import selectors
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import quote, unquote, urlsplit

from .git_projects import _MAIN, _SETTINGS, _env

#: Why there is no picture, as the approval card is told it.
NONE = ("no_page", "needs_build", "no_browser", "busy", "failed")
#: Free memory (MemAvailable) this job waits for, and the most that the browser and all it starts may use.
START_MIB, MEMORY_MIB = 1500, 700
SECONDS = 30
#: How often a wait looks whether its card is still open.
LOOKS = 0.2
#: One file of the page, and all that one view may ask for.
FILE_BYTES, PAGE_BYTES, FILES = 10 * 1024 * 1024, 40 * 1024 * 1024, 400
#: A commit can be small and still list billions of files, or hold a file that takes gigabytes to put together: what git
#: may say, use and take for one question here.
LIST_BYTES, GIT_MEMORY, GIT_SECONDS = 16 * 1024 * 1024, 512 * 1024 * 1024, 10
#: One message from the browser. The largest is a picture.
MESSAGE_BYTES = 8 * 1024 * 1024
#: One picture, as it goes to the card.
PICTURE_BYTES = 160 * 1024
PATH_LENGTH = 200
#: How much of a picture one frame carries: as text it fits a line, and each piece but the last is whole triples of bytes.
PIECE = 21_000
#: Where setup puts the one browser that takes them, in a folder named after its version, as root's own and with the
#: AppArmor entry that its sandbox needs (``preinstall/linux_system_payload.py``).
BROWSERS = Path("/opt/claudlobby-page-browser")
ORIGIN = "http://page.invalid"
_BLOB = ("100644", "100755")


@dataclass(frozen=True)
class View:
    name: str
    width: int
    height: int
    scale: float
    #: How far down the page the picture goes, in the page's own pixels.
    most: int
    mobile: bool


VIEWS = (View("phone", 390, 844, 2, 2400, True), View("desktop", 1280, 800, 1, 2400, False))


@dataclass(frozen=True)
class Page:
    path: str
    #: How many other pages the commit changes.
    others: int


@dataclass(frozen=True)
class Picture:
    view: str
    width: int
    height: int
    #: The page goes on below it.
    cut: bool
    data: bytes


class NoPicture(Exception):
    def __init__(self, why: str, detail: str = ""):
        super().__init__(detail or why)
        self.why = why


# --- the page, from git ---------------------------------------------------------

def _git(git_dir: Path, *args: str, most: int = LIST_BYTES, over: threading.Event | None = None) -> bytes:
    """What git says, within ``most`` bytes, ``GIT_MEMORY``, ``GIT_SECONDS`` and *over*. It ends with this call."""
    limits = ["/usr/bin/prlimit", f"--data={GIT_MEMORY}", f"--cpu={GIT_SECONDS}", "--"] if sys.platform == "linux" else []
    until, said = time.monotonic() + GIT_SECONDS, bytearray()
    try:
        git = subprocess.Popen([*limits, "git", f"--git-dir={git_dir}", *_SETTINGS, *args], env=_env(),
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise NoPicture("failed", "git") from exc
    with git, selectors.DefaultSelector() as ready:
        try:
            ready.register(git.stdout, selectors.EVENT_READ)
            while True:
                if over is not None and over.is_set() or time.monotonic() >= until or len(said) > most:
                    raise NoPicture("failed", "git " + args[0])
                if ready.select(LOOKS):
                    got = os.read(git.stdout.fileno(), 1 << 16)
                    if not got:
                        break
                    said += got
            if git.wait(LOOKS + max(0, until - time.monotonic())):
                raise NoPicture("failed", "git " + args[0])
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NoPicture("failed", "git " + args[0]) from exc
        finally:
            git.kill()
    return bytes(said)


def _paths(said: bytes) -> list[str]:
    return said.decode("utf-8", "surrogateescape").split("\0")[:-1]


def _is_page(path: str) -> bool:
    return path.lower().endswith((".html", ".htm"))


def _says(path: str) -> bool:
    """Can the card show this path as it is?"""
    return 0 < len(path) <= PATH_LENGTH and path.isprintable()


def choose(git_dir: Path, commit: str, base: str = _MAIN, over: threading.Event | None = None) -> Page:
    """The one page that *commit* changes since it left *base*, else the start page. A change to exactly one page shows
    that one: the start page would look unchanged, and the yes would be about something else. *base* is a full name: a tag
    called ``main``, which any bot can push, would come before the branch."""
    start = _git(git_dir, "merge-base", base, commit, over=over).decode().strip()
    rows = _paths(_git(git_dir, "diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", start, commit, over=over))
    pages = [(how, path) for how, path in zip(rows[::2], rows[1::2]) if _is_page(path)]
    there = [path for how, path in pages if how != "D"]
    if len(there) == 1:
        path = there[0]
    elif _git(git_dir, "ls-tree", "--name-only", commit, "index.html", over=over).strip():
        path = "index.html"
    else:
        raise NoPicture("no_page")
    if not _says(path):
        raise NoPicture("failed", "path")
    return Page(path, min(len([other for _, other in pages if other != path]), 999))


class Files:
    """The files of one commit, read as git has them. A link in it leads nowhere."""

    def __init__(self, git_dir: Path, commit: str, over: threading.Event | None = None):
        self.git_dir, self.over, self.known = git_dir, over, {}
        for row in _paths(_git(git_dir, "ls-tree", "-r", "-z", "--long", commit, over=over)):
            about, path = row.split("\t", 1)
            mode, kind, blob, size = about.split()
            if kind == "blob" and mode in _BLOB:
                self.known[path] = (blob, int(size))

    def read(self, path: str) -> bytes | None:
        blob, size = self.known.get(path, (None, 0))
        if blob is None or size > FILE_BYTES:
            return None
        return _git(self.git_dir, "cat-file", "blob", blob, most=FILE_BYTES, over=self.over)

    def at(self, url: str) -> str | None:
        """The file behind an address the page asks for."""
        if len(url) > 4096:
            return None
        parts = urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" != ORIGIN:
            return None
        path = str(PurePosixPath(unquote(parts.path).lstrip("/")))
        return next((it for it in (path, f"{path}/index.html" if path != "." else "index.html") if it in self.known), None)


_SCRIPT = re.compile(rb"<script\b[^<>]{0,1000}", re.I)
_SOURCE = re.compile(rb"\bsrc\s{0,9}=\s{0,9}[\"']?[^\"'\s>?]{1,500}\.(?:tsx?|jsx|vue|svelte)\b", re.I)


def _is_unbuilt(text: bytes) -> bool:
    """Does the page load what only a build makes runnable? It shows nothing before that. Only its beginning is read, in
    short steps: a search holds up everything else in this process, the answer to the card too."""
    return any(_SOURCE.search(tag[0]) for tag in _SCRIPT.finditer(text[:256 * 1024]))


# --- the browser ----------------------------------------------------------------

ARGUMENTS = (
    "--remote-debugging-pipe", "--no-first-run", "--no-default-browser-check", "--hide-scrollbars", "--mute-audio",
    "--disable-gpu", "--disable-software-rasterizer", "--disable-dev-shm-usage", "--disable-extensions", "--disable-sync",
    "--disable-background-networking", "--disable-component-update", "--disable-breakpad", "--disable-crash-reporter",
    "--disable-domain-reliability", "--disable-client-side-phishing-detection", "--no-pings", "--block-new-web-contents",
    "--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--renderer-process-limit=1", "--js-flags=--max-old-space-size=192")
#: The kernel calls it does without: a socket of any kind (a pair for its own processes stays); what could reach another
#: process, leave the service or outlive it; and what changes a file without opening it, which the file rules don't cover.
#: ``clone3`` says that it isn't there, and the usual way to start a process is taken. The service's end ends all of its
#: processes. ``page-browser.py`` adds the few that depend on what they are asked.
CALLS = ("~socket io_uring_setup io_uring_enter io_uring_register ptrace process_vm_readv process_vm_writev pidfd_getfd "
         "kill tkill tgkill pidfd_send_signal clone3:ENOSYS chmod fchmod fchmodat fchmodat2 @chown setxattr lsetxattr "
         "fsetxattr removexattr lremovexattr fremovexattr utime utimes utimensat futimesat shmget shmat shmctl msgget msgsnd "
         "msgrcv msgctl semget semop semtimedop semctl mq_open mq_unlink @keyring bpf perf_event_open userfaultfd")


def command(browser: Path, unit: str) -> list[str]:
    """How the browser is started: a service of its own that ends with the run."""
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    rules = {
        "SystemCallFilter": CALLS, "SystemCallErrorNumber": "EPERM",
        "SystemCallArchitectures": "native", "NoNewPrivileges": "yes", "UMask": "0077", "LimitCORE": "0",
        "MemoryMax": f"{MEMORY_MIB}M", "MemorySwapMax": "0", "TasksMax": "256", "OOMScoreAdjust": "1000", "OOMPolicy": "kill",
        "Nice": "19", "CPUWeight": "1", "LimitFSIZE": "64M",
        "RuntimeMaxSec": str(SECONDS), "TimeoutStopSec": "2", "RuntimeDirectory": unit, "RuntimeDirectoryMode": "0700",
        "WorkingDirectory": "/", "StandardError": "null"}
    locked = Path(__file__).with_name("_runtime_scripts") / "page-browser.py"
    return ["/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--pipe", f"--unit={unit}",
            *(f"--property={name}={value}" for name, value in rules.items()), "--",
            "/usr/bin/python3", "-I", str(locked), str(browser), str(runtime / unit),
            str(MEMORY_MIB * 1024 * 1024), *ARGUMENTS]


class Browser:
    """One browser over its own protocol: a message each way ends in a zero byte."""

    def __init__(self, argv: list[str], until: float, unit: str, over: threading.Event):
        self.unit, self.over = unit, over
        self.until, self.last, self.buffer, self.session, self.files = until, 0, bytearray(), None, None
        self.loaded, self.first, self.asked, self.sent = False, "", 0, 0
        try:
            self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise NoPicture("failed", "start") from exc
        self.ready = selectors.DefaultSelector()
        self.ready.register(self.process.stdout, selectors.EVENT_READ)

    def close(self):
        """Ends it and all it started, and its folder goes with the service. One whose commands end goes by itself; one
        that doesn't is stopped, and ``SECONDS`` ends what outlives this process."""
        self.ready.close()
        for pipe in (self.process.stdin, self.process.stdout):
            try:
                pipe.close()
            except OSError:
                pass  # What was still to be written to a browser that is gone.
        try:
            self.process.wait(1)
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(["/usr/bin/systemctl", "--user", "stop", self.unit], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
            self.process.kill()
            self.process.wait()

    def _send(self, method: str, session: str | None, **params) -> int:
        self.last += 1
        message = {"id": self.last, "method": method, "params": params, **({"sessionId": session} if session else {})}
        try:
            self.process.stdin.write(json.dumps(message).encode() + b"\0")
            self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise NoPicture("failed", "ended") from exc
        return self.last

    def _next(self, until: float) -> dict | None:
        """The next message, or None once *until* has come."""
        while (end := self.buffer.find(b"\0")) < 0:
            if self.over.is_set():
                raise NoPicture("failed", "over")
            wait = min(until, self.until) - time.monotonic()
            if wait <= 0:
                if time.monotonic() >= self.until:
                    raise NoPicture("failed", "time")
                return None
            if not self.ready.select(min(wait, LOOKS)):
                continue
            got = os.read(self.process.stdout.fileno(), 1 << 16)
            if not got:
                raise NoPicture("failed", "ended")
            self.buffer += got
            if len(self.buffer) > MESSAGE_BYTES:
                raise NoPicture("failed", "size")
        message = json.loads(self.buffer[:end])
        del self.buffer[:end + 1]
        return message

    def ask(self, method: str, **params) -> dict:
        at = self._send(method, self.session, **params)
        while True:
            message = self._next(self.until)
            if message is None:
                continue
            if message.get("id") == at:
                if "error" in message:
                    raise NoPicture("failed", method)
                return message["result"]
            self._heard(message)

    def rest(self, seconds: float, *, until_loaded: bool = False):
        """Goes on answering the page for that long."""
        end = time.monotonic() + seconds
        while time.monotonic() < end and not (until_loaded and self.loaded):
            message = self._next(end)
            if message is not None:
                self._heard(message)

    def _heard(self, message: dict):
        method, params = message.get("method"), message.get("params", {})
        if method == "Fetch.requestPaused":
            self._answer(params)
        elif method == "Page.loadEventFired":
            self.loaded = True
        elif method == "Page.javascriptDialogOpening":
            self._send("Page.handleJavaScriptDialog", self.session, accept=False)

    def _answer(self, params: dict):
        """One file that the page asks for, or none. The one document is the page itself: a form that is sent, a link
        that is followed or a page inside the page gets nothing."""
        request, at = params["request"], params["requestId"]
        url, document = request["url"], params.get("resourceType") == "Document"
        path = self.files.at(url) if request["method"] == "GET" else None
        if document and (not self.first or url != self.first):
            path = None
        elif document:
            self.first = ""
        self.asked += 1
        body = self.files.read(path) if path and self.asked <= FILES else None
        if body is None or self.sent + len(body) > PAGE_BYTES:
            self._send("Fetch.failRequest", self.session, requestId=at, errorReason="Aborted")
            return
        self.sent += len(body)
        kind = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if kind.startswith("text/"):
            kind += "; charset=utf-8"  # As the usual hosts say it.
        self._send("Fetch.fulfillRequest", self.session, requestId=at, responseCode=200,
                   responseHeaders=[{"name": "Content-Type", "value": kind}], body=base64.b64encode(body).decode())

    def picture(self, files: Files, path: str, view: View) -> Picture:
        self.session, self.files, self.loaded, self.asked, self.sent = None, files, False, 0, 0
        target = self.ask("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.ask("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self.ask("Page.enable")
        self.ask("Fetch.enable", patterns=[{"urlPattern": "*"}])
        self.ask("Emulation.setDeviceMetricsOverride", width=view.width, height=view.height,
                 deviceScaleFactor=view.scale, mobile=view.mobile)
        self.ask("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
        self.first = f"{ORIGIN}/{quote(path)}"
        # Its answer comes once the page begins to arrive, and that takes answers from here.
        if self.ask("Page.navigate", url=self.first).get("errorText"):
            raise NoPicture("failed", "page")
        self.rest(6, until_loaded=True)
        height = self._height()
        # What a page shows only once somebody scrolls to it.
        for at in range(0, min(height, view.most), view.height):
            self.ask("Runtime.evaluate", expression=f"window.scrollTo(0,{at})")
            self.rest(0.15)
        self.ask("Runtime.evaluate", expression="window.scrollTo(0,0)")
        self.rest(0.4)
        height = self._height()
        tall = max(1, min(height, view.most))
        for quality in (75, 50, 25, 8):
            data = base64.b64decode(self.ask(
                "Page.captureScreenshot", format="webp", quality=quality, captureBeyondViewport=True,
                clip={"x": 0, "y": 0, "width": view.width, "height": tall, "scale": 1})["data"])
            if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
                raise NoPicture("failed", "kind")
            if len(data) <= PICTURE_BYTES:
                break
        else:
            raise NoPicture("failed", "size")
        self.session, _ = None, self.ask("Page.disable")
        self.ask("Target.closeTarget", targetId=target)
        return Picture(view.name, round(view.width * view.scale), round(tall * view.scale), height > tall, data)

    def _height(self) -> int:
        return int(self.ask("Page.getLayoutMetrics")["cssContentSize"]["height"])


def take(git_dir: Path, commit: str, page: Page, browser: Path, over: threading.Event, *, views=VIEWS):
    """Yields the pictures of *page*, one for each view, or raises NoPicture: also within moments of *over*."""
    files = Files(git_dir, commit, over)
    text = files.read(page.path)
    if text is None:
        raise NoPicture("failed", "file")
    if _is_unbuilt(text):
        raise NoPicture("needs_build")
    unit = f"claudlobby-page-picture-{secrets.token_hex(6)}"
    shows = Browser(command(browser, unit), time.monotonic() + SECONDS, unit, over)
    try:
        for view in views:
            yield shows.picture(files, page.path, view)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        raise NoPicture("failed", type(exc).__name__) from exc
    finally:
        shows.close()


# --- the one that is taken for an open card -------------------------------------

def _browser(folder: Path = BROWSERS) -> Path:
    """The installed browser. No bot could have changed it: it and each folder above it are root's alone."""
    try:
        path = next((it / "chrome-headless-shell" for it in sorted(folder.iterdir(), reverse=True) if it.name[:1] != "."), None)
        if path is None:
            raise NoPicture("no_browser")
        for part in (path, *path.parents):
            info = part.lstat()
            if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
                raise NoPicture("no_browser", "owner")
        if not os.access(path, os.X_OK):
            raise NoPicture("no_browser")
    except OSError as exc:
        raise NoPicture("no_browser") from exc
    return path


@contextmanager
def _turn(root: Path, over: threading.Event):
    """This computer's one turn to take a picture. A second card, or the same one opened again, waits for the first to be
    done and never starts a browser beside it. ``busy``: the first takes longer than any may, the operator holds heavy
    runs or one is under way, or too little memory is free. This job's own line is lower than a bot's render has: it is
    one page for a few seconds, with a limit of its own, and the first to go when the computer runs short."""
    from .paths import load_lib_module
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    try:
        turn = os.open(runtime / "claudlobby-page-picture.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise NoPicture("failed", "runtime folder") from exc
    try:
        until = time.monotonic() + SECONDS + 5
        while True:
            try:
                fcntl.flock(turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if over.wait(LOOKS) or time.monotonic() >= until:
                    raise NoPicture("busy", "another") from None
            except OSError as exc:
                raise NoPicture("failed", "runtime folder") from exc
        slot = load_lib_module(Path(__file__).with_name("_runtime_scripts"), "heavy-slot.py")
        if slot is None:
            raise NoPicture("failed", "slot")
        try:
            folder = slot.slot_dir(root)
            hold = slot.host_hold(folder)
            if hold is not None and hold.standing or any(held for _, held, _ in slot.probe(folder, slot.slot_count(folder)[0])):
                raise NoPicture("busy", "held")
            free = slot._meminfo_mib(Path("/proc/meminfo"))
        except (OSError, ValueError) as exc:
            raise NoPicture("failed", "host") from exc
        if free < START_MIB:
            raise NoPicture("busy", "memory")
        yield
    finally:
        os.close(turn)


class Beside:
    """The pictures for one open card, as the bodies of its ``picture`` frames, taken while the person reads.

    A thread takes them and ends with them, or with the run: the browser is a service that ends with its pipe and after
    ``SECONDS``. Whatever goes wrong is a frame that says why there is none, never an error for the run."""

    def __init__(self, root: Path, git_dir: Path, commit: str, base: str = _MAIN):
        self.root, self.git_dir, self.commit, self.base = root, git_dir, commit, base
        self._bodies: SimpleQueue = SimpleQueue()
        self._heard, self._said = os.pipe()
        os.set_blocking(self._heard, False)
        self._is_over = threading.Event()
        self._say(none="taking")
        self._thread = threading.Thread(target=self._work, name="page-picture", daemon=True)
        self._thread.start()

    def fileno(self) -> int:
        return self._heard

    def next(self) -> dict | None:
        try:
            os.read(self._heard, 1)
            return self._bodies.get_nowait()
        except (OSError, Empty):
            return None

    def close(self):
        """The card has its answer, or is gone: nothing more is taken for it, and the browser ends."""
        self._is_over.set()

    def _say(self, **body):
        self._bodies.put({"commit": self.commit, **body})
        os.write(self._said, b".")

    def _work(self):
        try:
            with _turn(self.root, self._is_over):
                page = choose(self.git_dir, self.commit, self.base, self._is_over)
                with closing(take(self.git_dir, self.commit, page, _browser(), self._is_over)) as pictures:
                    for picture in pictures:
                        if self._is_over.is_set():
                            break
                        for body in pieces(page, picture):
                            self._say(**body)
        except NoPicture as why:
            self._say(none=why.why)
        except Exception:  # the card and its answer stand without it, whatever this was
            self._say(none="failed")
        finally:
            self._bodies.put(None)
            os.write(self._said, b".")


def beside(root: Path, git_dir: Path, commit: str) -> Beside | None:
    """None where the computer is short of processes or open files: the card stands without its pictures."""
    try:
        return Beside(root, git_dir, commit)
    except (OSError, RuntimeError):
        return None


def pieces(page: Page, picture: Picture):
    """One picture as the bodies of its frames, in order."""
    parts = [picture.data[at:at + PIECE] for at in range(0, len(picture.data), PIECE)]
    for part, data in enumerate(parts, 1):
        yield {"view": picture.view, "page": page.path, "others": page.others, "width": picture.width,
               "height": picture.height, "cut": picture.cut, "part": part, "parts": len(parts),
               "data": base64.b64encode(data).decode()}
