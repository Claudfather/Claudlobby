"""Check and sign what a bot sends to GitHub with ``gh``, and record each post on the Plane.

The composed ``tools/gh`` wrapper passes a command that may send text through
``_runtime_scripts/gh-post.sh``, which runs this file as a program: the standard library
only, and no claudlobby CLI, because a bot waits on every call. A signed post ends in

    — Laura, reviewer
    <!-- claudlobby:gp_3f9c… -->

the bot's name and role from ``tools/github-signature.json``, and a random ID that says
nothing about the task or the computer: ``claudlobby event show ev_3f9c…`` (the same
digits) reads the post's record on the computer that made it. It is a label, not
cryptographic proof: anyone can type one.

One command, in order: read each text it sends with the reader the public-write guard
uses (``gh-command.py``); apply the mention rule (``mention-rewrite.py``) to each, and sign
a post's body; record ``github_post`` (the ID, the bot, its open tasks, the repository and
the kind, never the text); run gh with the login it already has; record
``github_post_sent`` (the ID, the link gh printed, and why a post went out unsigned).

gh always gets the text read here. ``Sources.read`` reads a file or standard input once
and puts a copy in its place, on every road: a signed post, the mention rule alone, a form
this file cannot follow, a body too long to sign, a signature the host's list holds, and a
failure of this program (``gh-post.sh`` then runs the command ``Sources`` last wrote).

Nothing here stops a post: a form it cannot follow goes out as gh was given it, and a post
it cannot sign goes out unsigned, each said once on standard error and in
``github_post_sent``. An edit keeps the first author's signature, or none. A release, a
merge or revert, a comment given to ``close`` or ``reopen`` and a GraphQL mutation get the
mention rule and no signature.
"""

from __future__ import annotations

import sys

if __name__ == "__main__":  # the folder that holds the package, never the package's own files
    sys.path[0] = __file__.rsplit("/", 2)[0]

import gc  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import NamedTuple  # noqa: E402

_PACKAGE = Path(__file__).resolve().parent
_NATIVE = _PACKAGE / "_runtime_scripts"

MAX_BODY = 65536  # GitHub refuses a longer body, counted in characters
_STARTED_FD = 3  # gh-post.sh reads this to learn that gh has started
_STDIN = ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0")

_SIGNATURE = re.compile(r"(?m)^(?:— [^\n]*\n)?<!-- claudlobby:(gp_[0-9a-f]{32}) -->[ \t\r]*$")
_LINK = re.compile(
    r"https://\S+/(?:pull|issues)/\d+(?:#(?:issuecomment-|discussion_r|pullrequestreview-)\d+)?"
)
# A GraphQL string, block string or comment.
_GRAPHQL_TEXT = re.compile(r'"""(?:\\"""|(?!""")[\s\S])*"""|"(?:\\.|[^"\\\n])*"|#[^\n]*')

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
    """The command's text cannot be followed, so it goes out as gh was given it. Its
    text says why."""


def _beside(name: str):
    """A runtime script whose file name no ``import`` can spell."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), _NATIVE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_RULES = _beside("mention-rewrite")  # the mention rule, and the fence parser it shares


# --- the signature in a text ------------------------------------------------------------


def signatures(text: str) -> list[re.Match]:
    """The signatures in a text. One in a quotation or in code is text."""
    closed, left_open = _RULES.fences(text)
    inside = closed + ([(left_open[0], len(text))] if left_open else [])
    return [m for m in _SIGNATURE.finditer(text) if not any(a <= m.start() < b for a, b in inside)]


def unsigned(text: str) -> str:
    for m in reversed(signatures(text)):
        text = text[: m.start()].rstrip() + text[m.end() :]
    return text


def with_signature(text: str, signature: str) -> str:
    """The text ending in exactly this signature. A code block left open is closed
    first, or the signature would be part of the code."""
    text = unsigned(text)
    left_open = _RULES.fences(text)[1]
    if left_open:
        text = text.rstrip("\n") + "\n" + left_open[1]
    text = text.rstrip()
    return f"{text}\n\n{signature}" if text else signature


# --- the mention rule ---------------------------------------------------------------------


class Mentions:
    """The mention rule, with the lists its hook reads. Without the list of bot names
    every handle off the allowlist is still rewritten, and the missing list is
    reported: a bot name on the allowlist would pass."""

    def __init__(self):
        host = Path(os.environ.get("CLAUDLOBBY_ROOT", "")) / "runtime" / "_host"
        self.bots_file = os.environ.get("GH_MENTION_HANDLES_FILE") or str(host / "bot-handles")
        self.missing = not os.access(self.bots_file, os.R_OK)
        self.used = False
        self._bots = _RULES._load(self.bots_file)
        self._allowed = _RULES._load(os.environ.get("GH_MENTION_ALLOWLIST_FILE") or str(host / "mention-allowlist"))

    def __call__(self, text: str) -> str:
        self.used = True
        return _RULES.rewrite(text, self._bots, self._allowed)

    def within(self, document):
        self.used = True
        return _RULES.within(document, self._bots, self._allowed)

    def graphql(self, query: str) -> str:
        """A GraphQL document with the rule applied inside its strings when it is a
        mutation: what a mutation posts is in them, and a directive such as
        ``@include`` is outside them. A string is read with its escapes, as GitHub
        reads it."""
        if not re.search(r"\bmutation\b", _GRAPHQL_TEXT.sub(" ", query)):
            return query

        def one(m: re.Match) -> str:
            given = m.group(0)
            if given[0] == "#":
                return given
            if given.startswith('"""'):
                return f'"""{self(given[3:-3])}"""'
            try:
                text = json.loads(given)
            except ValueError:
                return self(given)
            new = self(text)
            return given if new == text else json.dumps(new, ensure_ascii=False)

        return _GRAPHQL_TEXT.sub(one, query)


# --- where the text comes from ---------------------------------------------------------------


class Sources:
    """The files and the standard input the command's text comes from, each read here
    once. ``read`` keeps what it read in a copy in the private folder gh-post.sh made,
    puts the copy in the command where the source was, and writes that command to
    ``argv`` in the folder before it returns, for gh-post.sh to run if this program
    fails. Every road to gh starts from ``args``, so gh never reads a source again."""

    def __init__(self, command, folder: str, held: bool):
        self.command, self.folder, self.held = command, folder, held
        self.values: dict = {}  # flag -> its value, with a copy where the source was
        self._stdin_read = False

    def read(self, flag, path: str, field: str | None = None) -> bytes:
        """What gh would read from ``path`` for this flag (for this ``gh api`` field)."""
        if not self.folder:
            raise Unreadable("there is no private folder to keep its text in")
        if path in _STDIN:
            if not self.held:
                raise Unreadable("its standard input was not held")
            data = b"" if self._stdin_read else sys.stdin.buffer.read()  # gh's first reader takes it all
            self._stdin_read = True
        else:
            try:
                data = Path(path).read_bytes()
            except OSError as exc:
                raise Unreadable(f"{path} cannot be read ({exc.strerror or type(exc).__name__})") from None
        copy = self.write(data)
        self.values[flag] = copy if field is None else f"{field}=@{copy}"
        part = os.path.join(self.folder, "argv.part")
        with open(part, "wb") as f:
            f.write(b"".join(os.fsencode(a) + b"\0" for a in self.args()))
        os.replace(part, os.path.join(self.folder, "argv"))
        return data

    def write(self, data: bytes) -> str:
        """A new file in the folder that holds ``data``."""
        fd, path = tempfile.mkstemp(dir=self.folder)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return path

    def args(self, changes: dict | None = None, add: list[str] = ()) -> list[str]:
        """The command with each copy in place, and these values too."""
        return self.command.rebuilt({**self.values, **(changes or {})}, add)


class Text(NamedTuple):
    flag: object  # the flag that gives it, from gh-command.py
    key: str  # title, subject, comment, body (release notes too), or a gh api field's key
    text: str  # as gh reads it
    read: bool  # from a file or standard input, now a copy; else typed in the command
    field: bool  # a gh api field, whose value is ``key=text``


# --- one command ---------------------------------------------------------------------------


class Post:
    """One ``gh`` command that sends text, and what it will send instead."""

    def __init__(self, gh: str, command, shared, who: dict, sources: Sources):
        self.gh, self.command, self.shared, self.who, self.sources = gh, command, shared, who, sources
        self.mentions = Mentions()
        self.hex = uuid.uuid4().hex
        self.id = f"gp_{self.hex}"
        self.kind = ""  # the kind of post; empty for a command that sends text but is not signed
        self.texts: list[Text] = []
        self.body: Text | None = None  # the post's body, or a release's notes
        self.document: dict | None = None  # gh api --input, decoded
        self.signature = ""  # what the post ends in, empty when it is not signed
        self.edits: str | None = None  # the ID of the post an edit changes
        self.link = ""  # an edit knows it before it is made
        self.unsigned = ""  # why a post goes out without a signature

    @property
    def is_edit(self) -> bool:
        return self.kind.endswith(" edit")

    def read(self) -> None:
        """Read the texts the command sends. Raises Unreadable when it sends one in a way
        this file cannot follow."""
        if self.command.group == "api":
            self._read_api()
        else:
            self._read_verb()

    def _typed(self, flag, key: str, value: str, field: bool = False) -> None:
        self.texts.append(Text(flag, key, os.fsencode(value).decode("utf-8", "replace"), False, field))

    def _read(self, flag, key: str, path: str, field: bool = False) -> None:
        data = self.sources.read(flag, path, key if field else None)
        self.texts.append(Text(flag, key, data.decode("utf-8", "replace"), True, field))

    def _given_body(self) -> str | None:
        if self.document is not None:
            return self.document.get("body") if isinstance(self.document.get("body"), str) else None
        return None if self.body is None else self.body.text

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
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if p.returncode == 1:
                self.unsigned = "the host's public-write list holds a word of the signature"
                return
            if p.returncode and not p.stderr.rstrip().endswith(b": absent"):  # no list: nothing to hold
                self.unsigned = "the host's public-write list cannot be read"
                return
        self.signature = f"{line}\n<!-- claudlobby:{self.id} -->"

    # gh's own verbs

    def _read_verb(self) -> None:
        c = self.command
        self.kind = _POST_VERBS.get((c.group, c.verb), "")
        if c.has("web", "-w", "dry-run", "delete-last"):
            self.kind = ""
            return  # gh sends nothing
        if c.has("editor", "-e") or c.given("recover"):
            raise Unreadable("its text comes from an editor or a saved draft")
        for name in ("title", "subject", "comment"):
            for flag in c.given(name)[-1:]:
                self._typed(flag, name, flag.value)
        files = [f for f in c.given("body-file", "notes-file") if f.value]  # a file beats text, as in gh
        if files:
            self._read(files[-1], "body", files[-1].value)
        for flag in c.given("body", "notes")[-1:] if not files else []:
            self._typed(flag, "body", flag.value)
        self.body = next((t for t in self.texts if t.key == "body"), None)
        approves = self.kind == "review" and c.has("approve", "-a")
        fills = self.kind == "pr create" and c.has("fill", "-f", "fill-first", "fill-verbose")
        if self.is_edit and self.body is None or self.kind and self.body is None and not (approves or fills):
            self.kind = ""  # a new title, or no text: gh refuses it or asks for it, and says why
        elif self.kind in ("comment", "review") and not approves and not self.body.text.strip():
            self.kind = ""  # a blank comment: gh refuses it, and says so
        elif c.has("edit-last"):
            self.kind, self.unsigned = "comment edit", "--edit-last is not signed"
        elif self.is_edit and len(c.words) > 1:
            self.unsigned = "one body goes to several posts"
        elif self.is_edit:
            repo = c.values("repo")
            self._editing(c.group, "view", *[w for _, w in c.words[:1]],
                          *(["-R", repo[-1]] if repo else []), "--json", "body,url")
        elif fills and self.body is None:
            self.unsigned = "--fill takes its body from the commits"
        elif self.kind:
            self._sign_as_new()

    # gh api

    def _read_api(self) -> None:
        c = self.command
        fields, inputs = c.fields(), c.given("input")
        method = (c.values("method") or ["POST" if fields or inputs else "GET"])[-1].upper()
        if method not in ("POST", "PATCH", "PUT"):
            return
        graphql = c.endpoint() == "graphql"
        for f in fields:
            if f.name in _RULES.FIELDS or graphql and f.key == "query":
                if f.raw or f.value[:1] != "@":
                    self._typed(f.flag, f.key, f.value, field=True)
                else:
                    self._read(f.flag, f.key, f.value[1:], field=True)
        if inputs:
            data = self.sources.read(inputs[-1], inputs[-1].value)
            try:
                self.document = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                raise Unreadable("its --input is not JSON") from None
            if not isinstance(self.document, dict):
                raise Unreadable("its --input is not a JSON object")
        if graphql:
            return  # the mention rule, never a signature
        path = _REPO_PATH.fullmatch(c.endpoint())
        self.kind = next((kind for pattern, kind in _POST_ENDPOINTS if path and pattern.fullmatch(path.group(1))), "")
        self.body = next((t for t in reversed(self.texts) if t.key == "body"), None)
        given = self._given_body()
        if self.is_edit and given is None:
            self.kind = ""  # a title, labels, a state: the mention rule, and no post to sign
        elif self.kind in ("comment", "review comment") and not (given or "").strip():
            self.kind = ""  # GitHub refuses it, and says so
        elif self.is_edit:
            host = [a for h in c.values("hostname")[-1:] for a in ("--hostname", h)]
            self._editing("api", re.sub(r"/events/?(?=$|\?)", "", c.endpoint()), *host)
        elif self.kind:
            self._sign_as_new()

    # what goes out

    def final_body(self) -> str | None:
        """The body that goes out: the mention rule, and the signature when it fits."""
        given, m = self._given_body(), self.mentions
        if not self.signature:
            return None if given is None else m(given)
        body = m(with_signature(given or "", self.signature))
        if len(body) > MAX_BODY:
            body, self.unsigned = m(unsigned(given or "")), f"with it the body is over GitHub's {MAX_BODY} characters"
        return body

    def command_line(self) -> list[str]:
        """The arguments to run gh with: the command with each copy in place, and the
        final text in place of each text it changes. A text keeps its form: one typed
        in the command stays typed, and one from a file or standard input is a file."""
        m, changes = self.mentions, {}
        body = self.final_body()
        for t in self.texts:
            new = body if t is self.body else m.graphql(t.text) if t.key == "query" else m(t.text)
            if new != t.text:
                value = self.sources.write(new.encode()) if t.read else new
                changes[t.flag] = f"{t.key}={'@' if t.read else ''}{value}" if t.field else value
        if self.document is not None:
            document = m.within(self.document)
            if self.command.endpoint() == "graphql" and isinstance(document.get("query"), str):
                document["query"] = m.graphql(document["query"])
            if body is not None:
                document["body"] = body
            if document != self.document:
                changes[self.command.given("input")[-1]] = self.sources.write(json.dumps(document).encode())
        add = []
        if body is not None and self.body is None and self.document is None:
            add = [f"--raw-field=body={body}" if self.command.group == "api" else f"--body={body}"]
        return self.sources.args(changes, add)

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
        # An object from before the fork may own a descriptor closed below; were the
        # collector to free it later, it would close whatever then had that number.
        gc.freeze()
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


def _run(gh: str, args: list[str]) -> tuple[int, bytes]:
    """Run gh. Standard input is where the reads here left it: a text read from it is
    now a copy, and a later reader gets nothing, as it would in gh."""
    p = subprocess.Popen([gh, *args], stdout=subprocess.PIPE)
    _close_started(b"started")
    reply = p.communicate()[0]
    sys.stdout.buffer.write(reply)
    sys.stdout.flush()
    return p.returncode if p.returncode >= 0 else 128 - p.returncode, reply


def main(argv: list[str]) -> int:
    try:
        return _main(*argv)
    finally:
        _close_started()


def _main(gh: str, identity: str, folder: str, stdin: str, *args: str) -> int:
    """``folder`` is the private folder gh-post.sh made, empty when it could make none;
    ``stdin`` is ``held`` when standard input is gh-post.sh's copy of it."""
    shared = _beside("gh-command")
    command = shared.read(list(args))
    with open(identity, encoding="utf-8") as f:
        who = json.load(f)
    post = Post(gh, command, shared, who, Sources(command, folder, stdin == "held"))
    why, typed = "", False
    try:
        if not command.has("help", "-h"):
            post.read()
        sent = post.command_line()
    except Unreadable as exc:
        sent, why, typed = post.sources.args(), str(exc), True
    if post.kind:
        problem = _record([_event("github_post", who, post.data(), f"ev_{post.hex}")], waits=True)
        if problem:
            _say(f"this post's record is not on the Plane: {problem}")
    code, reply = _run(gh, sent)
    why = (why or post.unsigned) if code == 0 else ""
    if why:
        _say(f"this went out as gh was given it, unchecked for mentions{', unsigned' if post.kind else ''}: {why}"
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
