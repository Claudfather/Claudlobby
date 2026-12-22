"""Check and sign what a bot sends to GitHub with ``gh``, and record each post on the Plane.

The composed ``tools/gh`` wrapper passes a command that may send text through
``_runtime_scripts/gh-post.sh``, which runs this file as a program. It is the
standard library only and starts no claudlobby CLI, because a bot waits on every
call. A signed post ends with

    — Laura, reviewer
    <!-- claudlobby:gp_3f9c… -->

The first line is the bot's name and role, which the composer writes into
``tools/github-signature.json``. The hidden ID is random. It says nothing about the
task or the computer, and ``claudlobby event show ev_3f9c…`` (the same digits) reads
the post's record on the computer that made it. This is a label, not cryptographic
proof: anyone can type one.

One command, in order:
  1. read the text it sends, through the reader the public-write guard uses
     (``gh-command.py``): a title, a body or release notes, ``gh api`` fields and
     an ``--input`` document, from the command, a file or standard input;
  2. apply the mention rule (``mention-rewrite.py``) to that text, and add the
     signature to a post's body;
  3. record ``github_post``: the ID, the bot, its open tasks, the repository and
     the kind of post, never its text;
  4. run the same ``gh``, with the login it already has;
  5. record ``github_post_sent``, the ID and the link gh printed, once the bot has
     its answer, with the reason when the post went out unsigned.

Nothing here stops a post. A form whose text this file cannot read goes out as typed,
and a post it cannot sign goes out unsigned; either is said once on standard error
and carried by ``github_post_sent``. A bug sends the command as typed too:
``gh-post.sh`` runs it when this program ends without saying that gh has started.

An edit keeps the post's signature, the first author's, and adds none to a post that
had none. The record says who made the edit.
"""

from __future__ import annotations

import sys

if __name__ == "__main__":  # the folder that holds the package, never the package's own files
    sys.path[0] = __file__.rsplit("/", 2)[0]

import importlib.util  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402

_PACKAGE = Path(__file__).resolve().parent
_NATIVE = _PACKAGE / "_runtime_scripts"

MAX_BODY = 65536  # GitHub refuses a longer body, counted in characters
_STARTED_FD = 3  # gh-post.sh reads this to learn that gh has started

_SIGNATURE = re.compile(r"(?m)^(?:— [^\n]*\n)?<!-- claudlobby:(gp_[0-9a-f]{32}) -->[ \t\r]*$")
_FENCE = re.compile(r"([ ]{0,3})(`{3,}|~{3,})(.*)")
_LINK = re.compile(
    r"https://\S+/(?:pull|issues)/\d+(?:#(?:issuecomment-|discussion_r|pullrequestreview-)\d+)?"
)

_POST_VERBS = {
    ("pr", "create"): "pr create",
    ("pr", "edit"): "pr edit",
    ("pr", "comment"): "comment",
    ("pr", "review"): "review",
    ("issue", "create"): "issue create",
    ("issue", "edit"): "issue edit",
    ("issue", "comment"): "comment",
}
# The same posts through ``gh api``: what follows repos/OWNER/NAME/ in the endpoint.
_POST_ENDPOINTS = [
    (re.compile(pattern), kind)
    for pattern, kind in (
        (r"pulls", "pr create"),
        (r"pulls/\d+", "pr edit"),
        (r"issues", "issue create"),
        (r"issues/\d+", "issue edit"),
        (r"issues/\d+/comments", "comment"),
        (r"issues/comments/\d+", "comment edit"),
        (r"pulls/\d+/reviews", "review"),
        (r"pulls/\d+/reviews/\d+(?:/events)?", "review edit"),
        (r"pulls/\d+/comments(?:/\d+/replies)?", "review comment"),
        (r"pulls/comments/\d+", "review comment edit"),
    )
]
_REPO_PATH = re.compile(r"(?:https://api\.github\.com)?/?repos/[^/]+/[^/]+/([^?]+?)/?(?:\?.*)?")


class Unreadable(Exception):
    """The command's text cannot be read, so it goes out as typed. Its text says why."""


def _beside(name: str):
    """A runtime script whose file name no ``import`` can spell."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), _NATIVE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the signature in a text ------------------------------------------------------------


def _fences(text: str) -> tuple[list[tuple[int, int]], str]:
    """(the ranges inside fenced code, the line that would close a fence left open)."""
    inside, at, opened, close = [], 0, 0, ""
    for line in text.splitlines(keepends=True):
        m = _FENCE.match(line.rstrip("\r\n"))
        if close:
            if m and m.group(2).startswith(close.strip()) and not m.group(3).strip():
                inside.append((opened, at + len(line)))
                close = ""
        elif m and not (m.group(2)[0] == "`" and "`" in m.group(3)):
            opened, close = at, m.group(1) + m.group(2)
        at += len(line)
    if close:
        inside.append((opened, at))
    return inside, close


def signatures(text: str) -> list[re.Match]:
    """The signatures in a text. One in a quotation or in code is text."""
    inside = _fences(text)[0]
    return [m for m in _SIGNATURE.finditer(text) if not any(a <= m.start() < b for a, b in inside)]


def unsigned(text: str) -> str:
    for m in reversed(signatures(text)):
        text = text[: m.start()].rstrip() + text[m.end() :]
    return text


def with_signature(text: str, signature: str) -> str:
    """The text ending in exactly this signature. A code block left open is closed
    first, or the signature would be part of the code."""
    text = unsigned(text)
    close = _fences(text)[1]
    if close:
        text = text.rstrip("\n") + "\n" + close
    text = text.rstrip()
    return f"{text}\n\n{signature}" if text else signature


# --- the mention rule ---------------------------------------------------------------------


class Mentions:
    """The mention rule, with the lists its hook reads. Without the list of bot names
    every handle off the allowlist is still rewritten, and the missing list is
    reported: a bot name on the allowlist would pass."""

    def __init__(self):
        host = Path(os.environ.get("CLAUDLOBBY_ROOT", "")) / "runtime" / "_host"
        self.rules = _beside("mention-rewrite")
        self.bots_file = os.environ.get("GH_MENTION_HANDLES_FILE") or str(host / "bot-handles")
        self.missing = not os.access(self.bots_file, os.R_OK)
        self.used = False
        self._bots = self.rules._load(self.bots_file)
        self._allowed = self.rules._load(
            os.environ.get("GH_MENTION_ALLOWLIST_FILE") or str(host / "mention-allowlist"))

    def __call__(self, text: str) -> str:
        self.used = True
        return self.rules.rewrite(text, self._bots, self._allowed)

    def within(self, document):
        self.used = True
        return self.rules.within(document, self._bots, self._allowed)


def _holds(value, key: str) -> bool:
    """Whether a decoded JSON value has this key at any depth."""
    if isinstance(value, dict):
        return key in value or any(_holds(v, key) for v in value.values())
    return isinstance(value, list) and any(_holds(v, key) for v in value)


# --- one command ---------------------------------------------------------------------------


class Post:
    """One ``gh`` command that sends text, and what it will send instead."""

    def __init__(self, gh: str, command, shared, who: dict, stdin):
        self.gh, self.command, self.shared, self.who, self._stdin = gh, command, shared, who, stdin
        self.mentions = Mentions()
        self.hex = uuid.uuid4().hex
        self.id = f"gp_{self.hex}"
        self.kind = ""  # the kind of post; empty for a command that sends text but posts nothing
        self.title: str | None = None  # as given; None when the command gives none
        self.body: str | None = None  # a body or release notes, as given
        self.fields: dict[str, str] = {}  # the gh api fields the mention rule reads, as given
        self.document: dict | None = None  # gh api --input, decoded
        self.signature = ""  # what the post ends in, empty when it is not signed
        self.edits: str | None = None  # the ID of the post an edit changes
        self.link = ""  # an edit knows it before it is made
        self.unsigned = ""  # why a post goes out without a signature

    @property
    def is_edit(self) -> bool:
        return self.kind.endswith(" edit")

    def read(self) -> bool:
        """Whether the command sends text this file handles. Raises Unreadable when it
        does in a way this file cannot follow."""
        if self.command.has("help", "-h"):
            return False
        return self._read_api() if self.command.group == "api" else self._read_verb()

    def _text(self, source: str, value: str) -> str:
        """A text from where the command says it is, as gh would read it."""
        try:
            data = (os.fsencode(value) if source == "text"
                    else self._stdin() if source == "stdin" else Path(value).read_bytes())
            return data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Unreadable(f"its {source} cannot be read ({type(exc).__name__})") from None

    def _file(self, name: str) -> str:
        return self._text("stdin" if name == "-" else "file", name)

    def _ask(self, *args: str) -> str:
        """What gh answers to a read, with the login of the post itself."""
        p = subprocess.run([self.gh, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL)
        if p.returncode:
            raise Unreadable(f"`gh {' '.join(args[:2])}` failed (exit {p.returncode})")
        return p.stdout.decode("utf-8", "replace")

    def _editing(self, *read: str) -> None:
        """Keep the signature of the post an edit changes: the first author's, or none."""
        try:
            now = json.loads(self._ask(*read))
        except (Unreadable, ValueError) as exc:
            self.unsigned = f"the post it edits could not be read: {exc}"
            return
        self.link = now.get("url") or now.get("html_url") or ""
        kept = signatures(now.get("body") or "")
        self.signature = kept[-1].group(0).rstrip() if kept else ""
        self.edits = kept[-1].group(1) if kept else None

    def _sign_as_new(self) -> None:
        line = f"— {self.who['name']}, {self.who['role']}"
        if self.who.get("public_write_guard"):  # the hook judged the rest of the text
            p = subprocess.run([str(_NATIVE / "public-write-guard.py"), "--count"], input=line.encode(),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if p.returncode:
                self.unsigned = ("the host's public-write list holds a word of the signature" if p.returncode == 1
                                 else "the host's public-write list cannot be read")
                return
        self.signature = f"{line}\n<!-- claudlobby:{self.id} -->"

    # gh's own verbs

    def _read_verb(self) -> bool:
        c = self.command
        self.kind = _POST_VERBS.get((c.group, c.verb), "")
        title, source = c.values("title"), c.body()
        approves = self.kind == "review" and c.has("approve", "-a")
        fills = self.kind == "pr create" and c.has("fill", "-f", "fill-first", "fill-verbose")
        if (c.group, c.verb) == ("release", "create"):
            pass  # release notes: the mention rule, never a signature
        elif not self.kind or c.has("web", "-w", "dry-run", "delete-last") or (
            source is None and not (fills or approves or self.is_edit and title)
        ):
            self.kind = ""
            return False  # labels, reviewers and the like, or a post gh refuses and says why
        if c.has("editor", "-e") or c.given("recover"):
            raise Unreadable("its text comes from an editor or a saved draft")
        if fills:
            raise Unreadable("--fill takes its text from the commits")
        self.title = os.fsencode(title[-1]).decode("utf-8", "replace") if title else None
        if source is not None:
            self.body = self._text(*source)
        if self.is_edit and self.body is None:
            self.kind = ""  # a title alone: the mention rule, and no post to sign
        if not self.kind:
            return True
        if not (self.body or "").strip() and self.kind in ("comment", "review") and not approves:
            self.kind = ""
            return False  # a blank comment: gh refuses it, and says so
        if c.has("edit-last"):
            self.kind, self.unsigned = "comment edit", "--edit-last is not signed"
        elif self.is_edit and self.body is not None:
            if len(c.words) > 1:
                self.unsigned = "one body goes to several posts"
            else:
                repo = c.values("repo")
                self._editing(c.group, "view", *[w for _, w in c.words[:1]],
                              *(["-R", repo[-1]] if repo else []), "--json", "body,url")
        elif not self.is_edit:
            self._sign_as_new()
        return True

    # gh api

    def _read_api(self) -> bool:
        c = self.command
        fields, inputs = c.fields(), c.values("input")
        method = (c.values("method") or ["POST" if fields or inputs else "GET"])[-1].upper()
        named = [f for f in fields if f.key in self.mentions.rules.FIELDS]
        if method not in ("POST", "PATCH", "PUT") or not (named or inputs):
            return False
        path = _REPO_PATH.fullmatch(c.endpoint())
        self.kind = next((kind for pattern, kind in _POST_ENDPOINTS if path and pattern.fullmatch(path.group(1))), "")
        if inputs:
            try:
                self.document = json.loads(self._file(inputs[-1]))
            except ValueError:
                raise Unreadable("its --input is not JSON") from None
            if not isinstance(self.document, dict):
                raise Unreadable("its --input is not a JSON object")
        self.fields = {f.key: self._field(f) for f in named}
        if c.endpoint() == "graphql":
            if "body" in self.fields or _holds(self.document, "body"):
                self.kind, self.unsigned = "graphql", "a post through GraphQL is not signed"
            return True
        given = self.document if self.document is not None else self.fields
        self.title, self.body = (given.get(k) if isinstance(given.get(k), str) else None for k in ("title", "body"))
        if self.is_edit and self.body is None:
            self.kind = ""  # a title, labels, a state: the mention rule, and no post to sign
        if self.kind in ("comment", "review comment") and not (self.body or "").strip():
            self.kind = ""
            return False  # GitHub refuses it, and says so
        if self.is_edit and self.body is not None:
            host = [a for h in c.values("hostname")[-1:] for a in ("--hostname", h)]
            self._editing("api", re.sub(r"/events/?(?=$|\?)", "", c.endpoint()), *host)
        elif self.kind and not self.is_edit:
            self._sign_as_new()
        return True

    def _field(self, field) -> str:
        if not field.raw and field.value[:1] != "@" and re.search(r"\{(?:owner|repo|branch)\}", field.value):
            raise Unreadable(f"gh fills in a placeholder in its {field.key}")
        if field.raw or field.value[:1] != "@":
            return self._text("text", field.value)
        return self._file(field.value[1:])

    # what goes out

    def final_body(self) -> str | None:
        """The body that goes out: the mention rule, and the signature when it fits."""
        m = self.mentions
        if not self.signature:
            return None if self.body is None else m(self.body)
        body = m(with_signature(self.body or "", self.signature))
        if len(body) > MAX_BODY:
            body, self.unsigned = m(unsigned(self.body or "")), f"with it the body is over GitHub's {MAX_BODY} characters"
        return body

    def command_line(self) -> tuple[list[str], bytes | None]:
        """The arguments to run gh with, and its standard input when this file gives
        one: the same command, with the final text in place of the one given."""
        c, m = self.command, self.mentions
        title = None if self.title is None else m(self.title)
        body = self.final_body()
        if c.group == "api" and self.document is not None:
            document = m.within(self.document)
            if body is not None:
                document["body"] = body
            if document == self.document:
                return c.args, None
            return c.rebuilt(c.given("input"), ["--input", "-"]), json.dumps(document).encode()
        if c.group == "api":
            final = {key: m(text) for key, text in self.fields.items()}
            if body is not None:
                final["body"] = body
            final = {key: text for key, text in final.items() if text != self.fields.get(key)}
            drop = [f.flag for f in c.fields() if f.key in final]
            add = [a for key, text in final.items() if key != "body" for a in ("-f", f"{key}={text}")]
            add += ["-F", "body=@-"] if "body" in final else []
            return c.rebuilt(drop, add), final["body"].encode() if "body" in final else None
        new_title = title is not None and title != self.title
        new_body = body is not None and body != self.body
        drop = (c.given("title") if new_title else []) + (
            c.given("body", "body-file", "notes", "notes-file") if new_body else [])
        add = ([f"--title={title}"] if new_title else []) + (
            ["--notes-file" if c.group == "release" else "--body-file", "-"] if new_body else [])
        return c.rebuilt(drop, add), body.encode() if new_body else None

    def data(self) -> dict:
        repo = self.shared.repository(self.command, os.getcwd(), os.environ.get("GH_REPO"))
        out = {"id": self.id, "kind": self.kind, "repo": "/".join(repo or ()).strip("/"),
               "tasks": _open_tasks(self.who)}
        if self.is_edit:
            out["edits"] = self.edits
        return out


def _link_in(reply: bytes) -> str:
    """The post's link in what gh printed: ``html_url`` of an API answer, or a line that
    is one, which every posting verb but ``pr review`` prints last."""
    text = reply.decode("utf-8", "replace").strip()
    try:
        said = json.loads(text)
        return (said.get("html_url") or "") if isinstance(said, dict) else ""
    except ValueError:
        lines = [ln.strip() for ln in text.splitlines()]
        return next((ln for ln in reversed(lines) if _LINK.fullmatch(ln)), "")


# --- the Plane -----------------------------------------------------------------------------


def _open_tasks(who: dict) -> list[str] | None:
    """The bot's open tasks: none is ``[]``, and a Plane that cannot be read is None."""
    try:
        readers = _beside("plane-readers")
        plane = readers.connect(os.environ["CLAUDLOBBY_ROOT"])
        rows = readers.open_assignments(plane, who["fleet"], who["bot"])
        found = [plane.execute(readers.WORK_ITEM_SQL, (row[2],)).fetchone() for row in rows]
        return list(dict.fromkeys(task[0] for task in found if task))
    except Exception:
        return None


def _event(event: str, who: dict, data: dict, event_id: str | None = None) -> dict:
    """One Plane event about this bot, for ``_record``."""
    from claudlobby.plane.fleet_events import fleet_event_request

    return fleet_event_request(event, fleet=who["fleet"], subject_kind="actor",
                               subject=f"bot:{who['fleet']}/{who['bot']}", source="github-signature",
                               data=data, event_id=event_id)


def _record(rows: list[dict], waits: bool = False) -> str:
    """Record events in one call to the runtime's recording adapter. Returns what went
    wrong, empty when the Plane has them. No GitHub token reaches the programs this
    starts."""
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env["PLANE_EMIT_CLASS"] = "hook" if waits else "background"
    p = subprocess.run([str(_NATIVE / "plane-emit.sh")], input=json.dumps({"events": rows}), env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
    if p.returncode == 6:
        return "it waits on this computer until the Plane is back"
    said = p.stderr.strip().splitlines()
    return "" if p.returncode == 0 else said[-1] if said else f"plane-emit.sh exit {p.returncode}"


def _script_error(who: dict, message: str) -> dict:
    return _event("script_error", who, {"script": "github_signature.py", "exit_code": 1, "message": message})


def _open_descriptors() -> list[int]:
    for folder in ("/dev/fd", "/proc/self/fd"):
        try:
            return [int(name) for name in os.listdir(folder)]
        except (OSError, ValueError):
            continue
    return []


def _afterwards(who: dict, events) -> None:
    """Record what ``events()`` gives once the bot has its answer, in a process that
    holds none of the bot's files."""
    if os.fork():
        return
    try:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        for fd in _open_descriptors():
            if fd > 2:
                try:
                    os.close(fd)
                except OSError:
                    pass  # the listing's own descriptor, closed when the listing ended
        try:
            found = events()
        except Exception as exc:
            found = [_script_error(who, f"a post went out and its record is not complete: "
                                        f"{type(exc).__name__}: {exc}")]
        if found:
            _record(found)
    finally:
        os._exit(0)


# --- the command ---------------------------------------------------------------------------


def _say(line: str) -> None:
    print(f"gh: {line}", file=sys.stderr, flush=True)


_started_open = True  # descriptor 3, until this file closes it


def _close_started(word: bytes = b"") -> None:
    """Close descriptor 3, once, first writing ``word``: "started" tells gh-post.sh that
    gh has started, so that it does not send the command again."""
    global _started_open
    if not _started_open:
        return
    _started_open = False
    try:
        if word:
            os.write(_STARTED_FD, word)
        os.close(_STARTED_FD)
    except OSError:
        pass  # run without gh-post.sh


def _run(gh: str, args: list[str], stdin: bytes | None) -> tuple[int, bytes]:
    p = subprocess.Popen([gh, *args], stdin=None if stdin is None else subprocess.PIPE,
                         stdout=subprocess.PIPE)
    _close_started(b"started")
    reply = p.communicate(stdin)[0]
    sys.stdout.buffer.write(reply)
    sys.stdout.flush()
    return p.returncode if p.returncode >= 0 else 128 - p.returncode, reply


def main(argv: list[str]) -> int:
    try:
        return _main(*argv)
    finally:
        _close_started()


def _main(gh: str, identity: str, *args: str) -> int:
    shared = _beside("gh-command")
    held: list[bytes] = []

    def stdin() -> bytes:
        if not held:
            held.append(sys.stdin.buffer.read())
        return held[0]

    with open(identity, encoding="utf-8") as f:
        who = json.load(f)
    post, why, typed = Post(gh, shared.read(list(args)), shared, who, stdin), "", False
    sent, stream = list(args), None
    try:
        if post.read():
            sent, stream = post.command_line()
    except Unreadable as exc:
        sent, stream, why, typed = list(args), None, str(exc), True
    if stream is None and held:
        stream = held[0]  # what the command reads, as it was given
    if post.kind:
        problem = _record([_event("github_post", who, post.data(), f"ev_{post.hex}")], waits=True)
        if problem:
            _say(f"this post's record is not on the Plane: {problem}")
    code, reply = _run(gh, sent, stream)
    why = (why or post.unsigned) if code == 0 else ""
    if why:
        _say(f"this went out as typed, unchecked for mentions{', unsigned' if post.kind else ''}: {why}"
             if typed else f"this went out without a signature: {why}")
    missing = post.mentions.missing and post.mentions.used
    if missing:
        _say(f"no list of bot names at {post.mentions.bots_file}, so a bot name on the mention allowlist is not rewritten")

    def events() -> list:
        found = []
        if post.kind and code == 0:
            sent_data = {"id": post.id, "link": post.link or _link_in(reply)}
            found.append(_event("github_post_sent", who, {**sent_data, "reason": why} if why else sent_data))
        if missing:
            found.append(_script_error(who, f"no list of bot names at {post.mentions.bots_file}, so the "
                                            "mention rule ran without one"))
        return found

    if post.kind and code == 0 or missing:
        try:
            _afterwards(who, events)
        except OSError as exc:  # no process for it: the post is out, and its answer stands
            _say(f"this post's record is not complete: {exc}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
