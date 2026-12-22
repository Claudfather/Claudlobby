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

gh always gets the text read here. ``Sources`` reads a file or standard input once and
gives gh what it read, on every road: a signed post, the mention rule alone, a form this
file cannot follow, a body too long to sign, a signature the host's list holds, and a
failure of this program (``gh-post.sh`` then runs the command ``Sources`` last wrote).

Nothing here stops a post: a form it cannot follow goes out as gh was given it, and a post
it cannot sign goes out unsigned, each said once on standard error and in
``github_post_sent``. Nothing is sent only when the text read can no longer reach gh
whole (two texts read once whose copies cannot be written, or a failure of this program
after reading one with no whole copy): an empty text in its place would erase what a post
holds. An edit keeps the first author's signature, or none. A release, a merge or revert,
a comment given to ``close`` or ``reopen`` and a GraphQL mutation get the mention rule and
no signature.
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
import tempfile  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import NamedTuple  # noqa: E402

_PACKAGE = Path(__file__).resolve().parent
_NATIVE = _PACKAGE / "_runtime_scripts"

MAX_BODY = 65536  # GitHub refuses a longer body, counted in characters
_STDIN = ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0")
_KEEP = ("path", "contents")  # a file's, in a commit: the mention rule never touches them

_SIGNATURE = re.compile(r"(?m)^(?:— [^\n]*\n)?<!-- claudlobby:(gp_[0-9a-f]{32}) -->[ \t\r]*$")
_LINK = re.compile(
    r"https://\S+/(?:pull|issues)/\d+(?:#(?:issuecomment-|discussion_r|pullrequestreview-)\d+)?"
)
# A GraphQL string or block string, with the name it is given to (``path: "…"``), or a comment.
_GRAPHQL_TEXT = re.compile(r'(?:(\w+)\s*:\s*)?("""(?:\\"""|(?!""")[\s\S])*"""|"(?:\\.|[^"\\\n])*")|#[^\n]*')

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


class Lost(Exception):
    """A text read once can no longer reach gh whole, so nothing is sent. Its text says why."""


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


def _kept(key: str | None, text: str) -> bool:
    """What a GraphQL mutation sends that the mention rule leaves alone: a file's path or
    contents, and outside the text fields a string with a ``/`` and no space (a path
    given in a variable, a branch)."""
    name = (re.findall(r"[A-Za-z_]+", key or "") or [""])[-1].lower()
    return name in _KEEP or name not in _RULES.FIELDS and "/" in text and not re.search(r"\s", text)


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

    @staticmethod
    def is_mutation(query: str) -> bool:
        return bool(re.search(r"\bmutation\b", _GRAPHQL_TEXT.sub(" ", query)))

    def graphql(self, query: str) -> str:
        """A GraphQL document with the rule applied inside its strings when it is a
        mutation: what a mutation posts is in them, and a directive such as
        ``@include`` is outside them. A string is read with its escapes, as GitHub
        reads it; one it keeps (``_kept``) stays as it is."""
        if not self.is_mutation(query):
            return query

        def one(m: re.Match) -> str:
            given = m.group(2)
            if given is None or _kept(m.group(1), given):
                return m.group(0)  # a comment, a path, a branch, or a file's contents
            if given.startswith('"""'):
                new = f'"""{self(given[3:-3])}"""'
            else:
                try:
                    text = json.loads(given, strict=False)  # a raw tab is GraphQL too
                    new = self(text)
                    new = given if new == text else json.dumps(new, ensure_ascii=False)
                except ValueError:
                    new = self(given)
            return m.group(0)[: m.start(2) - m.start()] + new

        return _GRAPHQL_TEXT.sub(one, query)

    def strings(self, value, key: str = ""):
        """A decoded JSON value with the rule applied to every string in it that it does
        not keep."""
        if isinstance(value, str):
            return value if _kept(key, value) else self(value)
        if isinstance(value, list):
            return [self.strings(v, key) for v in value]
        return {k: self.strings(v, k) for k, v in value.items()} if isinstance(value, dict) else value


# --- where the text comes from ---------------------------------------------------------------


class Sources:
    """The files and the standard input the command's text comes from, each read here
    once, and what gh reads in their place: a copy in the private folder gh-post.sh made;
    else, when the copy cannot be written whole, the file itself if it can be read again,
    or standard input fed from memory, which one text at most can have. ``argv`` in the
    folder is the command gh-post.sh runs if this program fails. It is there only while
    that command would send what was read here."""

    def __init__(self, command, folder: str):
        self.command, self.folder = command, folder
        self.values: dict = {}  # flag -> what gh reads in the source's place
        self.feed: bytes | None = None  # gh's standard input, from memory
        self._fed = None  # the flag it is for
        self._stdin_read = False

    def read(self, flag, path: str, field: str | None = None) -> bytes:
        """What gh would read from ``path`` for this flag (for this ``gh api`` field)."""
        once = path in _STDIN or path.startswith(("/dev/fd/", "/proc/self/fd/")) or not os.path.isfile(path)
        if once:
            self._forget()  # until a whole copy is kept, a failure could send nothing right
        try:
            if path in _STDIN:
                data = b"" if self._stdin_read else sys.stdin.buffer.read()  # gh's first reader takes it all
                self._stdin_read = True
            else:
                data = Path(path).read_bytes()
        except (OSError, AttributeError) as exc:  # AttributeError: no standard input at all
            self._publish()
            raise Unreadable(f"{path} cannot be read ({getattr(exc, 'strerror', '') or type(exc).__name__})") from None
        self.put(flag, data, field, None if once else path)
        self._publish()
        return data

    def put(self, flag, data: bytes, field: str | None = None, again: str | None = None) -> None:
        """Give gh ``data`` for this flag. ``again`` is a file that still holds it. ``argv``
        stays as it was: it sends what was read."""
        try:
            value = self._copy(data)
        except OSError as exc:
            taken = any(f != flag and f not in self.values and _from_stdin(f) for f in self.command.flags)
            if again is not None:
                value = again
            elif self._fed in (None, flag) and not taken:
                self.feed, self._fed, value = data, flag, "-"
            else:
                raise Lost(f"a text it read could not be kept whole ({exc.strerror or exc}), and standard "
                           "input carries only one text; gh would have sent an empty one") from None
        self.values[flag] = value if field is None else f"{field}=@{value}"

    def _copy(self, data: bytes) -> str:
        """A new file in the folder that holds ``data`` whole."""
        fd, path = tempfile.mkstemp(dir=self.folder)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        except OSError:
            os.unlink(path)
            raise
        return path

    def _publish(self) -> None:
        """Write ``argv``. A command fed from memory leaves none, and a write that fails
        leaves what was there, which still sends what was read, or nothing."""
        if self.feed is not None:
            return self._forget()
        part = os.path.join(self.folder, "argv.part")
        try:
            with open(part, "wb") as f:
                f.write(b"".join(os.fsencode(a) + b"\0" for a in self.args()))
            os.replace(part, os.path.join(self.folder, "argv"))
        except OSError:
            pass

    def _forget(self) -> None:
        _remove(os.path.join(self.folder, "argv"))

    def args(self, changes: dict | None = None, add: list[str] = ()) -> list[str]:
        """The command with what gh reads in place of each source, and these values too."""
        return self.command.rebuilt({**self.values, **(changes or {})}, add)


def _from_stdin(flag) -> bool:
    """Whether gh reads this flag's text from standard input."""
    if flag.name in ("body-file", "notes-file", "input"):
        return flag.value in _STDIN
    return flag.name == "field" and (flag.value or "").partition("=")[2] in [f"@{p}" for p in _STDIN]


class Text(NamedTuple):
    flag: object  # the flag that gives it, from gh-command.py
    key: str  # title, subject, comment, body (release notes too), or a gh api field's key
    text: str  # as gh reads it
    read: bool  # from a file or standard input; else typed in the command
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
        self.mutation = False  # a GraphQL mutation: every string it sends gets the mention rule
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
        if c.endpoint() == "graphql":  # the mention rule, never a signature
            for f in [f for f in fields if f.key == "query"][-1:]:
                self._field(f)
            self._input(inputs)
            query = self.texts[-1].text if self.texts else (self.document or {}).get("query")
            self.mutation = isinstance(query, str) and Mentions.is_mutation(query)
            for f in fields if self.mutation else ():  # what a mutation sends, but a file's path and contents
                if f.key != "query" and f.name not in _KEEP:
                    self._field(f)
            return
        for f in fields:
            if f.name in _RULES.FIELDS:
                self._field(f)
        self._input(inputs)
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

    def _field(self, f) -> None:
        if f.raw or f.value[:1] != "@":
            self._typed(f.flag, f.key, f.value, field=True)
        else:
            self._read(f.flag, f.key, f.value[1:], field=True)

    def _input(self, inputs) -> None:
        if not inputs:
            return
        try:
            self.document = json.loads(self.sources.read(inputs[-1], inputs[-1].value).decode("utf-8", "replace"))
        except ValueError:
            raise Unreadable("its --input is not JSON") from None
        if not isinstance(self.document, dict):
            raise Unreadable("its --input is not a JSON object")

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
        """The arguments to run gh with: what gh reads in place of each source, and the
        final text in place of each text it changes. A text keeps its form: one typed in
        the command stays typed, and one from a file or standard input is read as one."""
        m, changes = self.mentions, {}
        body = self.final_body()
        for t in self.texts:
            if t is self.body or t.key == "query":
                new = body if t is self.body else m.graphql(t.text)
            else:
                new = t.text if t.field and _kept(t.key, t.text) else m(t.text)
            if new != t.text and t.read:
                self.sources.put(t.flag, new.encode(), t.key if t.field else None)
            elif new != t.text:
                changes[t.flag] = f"{t.key}={new}" if t.field else new
        if self.document is not None:
            document = dict(self.document)
            if self.command.endpoint() != "graphql":
                document = m.within(document)
            elif self.mutation:
                if isinstance(document.get("query"), str):
                    document["query"] = m.graphql(document["query"])
                if "variables" in document:
                    document["variables"] = m.strings(document["variables"])
            if body is not None:
                document["body"] = body
            if document != self.document:
                self.sources.put(self.command.given("input")[-1], json.dumps(document).encode())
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
    """Record events with the runtime's recording adapter, which no GitHub token reaches.
    Returns what went wrong, empty when the Plane has them. Not waited on, it is started
    on its own and given the rows: the bot has its answer."""
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env["PLANE_EMIT_CLASS"] = "hook" if waits else "background"
    p = subprocess.Popen([str(_NATIVE / "plane-emit.sh")], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE if waits else subprocess.DEVNULL, env=env, start_new_session=not waits)
    given = json.dumps({"events": rows}).encode()
    if not waits:
        p.stdin.write(given)
        p.stdin.close()
        return ""
    said = p.communicate(given)[1].decode("utf-8", "replace").strip().splitlines()
    if p.returncode == 6:
        return "it waits on this computer until the Plane is back"
    return "" if p.returncode == 0 else said[-1] if said else f"plane-emit.sh exit {p.returncode}"


def _script_error(who: dict, message: str) -> dict:
    return _event("script_error", who, {"script": "github_signature.py", "exit_code": 1, "message": message})


def _afterwards(post: Post, who: dict, code: int, reply: bytes, why: str, missing: bool) -> None:
    """Record what followed the send."""
    rows = []
    try:
        if post.kind and code == 0:
            sent = {"id": post.id, "link": post.link or _link_in(reply)}
            rows.append(_event("github_post_sent", who, {**sent, "reason": why} if why else sent))
        if missing:
            rows.append(_script_error(who, f"no list of bot names at {post.mentions.bots_file}, so the "
                                           "mention rule ran without one"))
    except Exception as exc:
        rows = [_script_error(who, f"a post went out and its record is not complete: {type(exc).__name__}: {exc}")]
    if rows:
        _record(rows)


# --- the command ---------------------------------------------------------------------------


def _say(line: str) -> None:
    print(f"gh: {line}", file=sys.stderr, flush=True)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _run(gh: str, args: list[str], feed: bytes | None, link: bool, folder: str) -> tuple[int, bytes]:
    """Run gh, with ``feed`` on its standard input when a text comes from memory, and
    its standard output read only when the record needs the link it prints. It gets
    every descriptor the bot's command gave it. gh-post.sh sends the command itself
    only while ``pending`` is there, so it goes before gh starts, and is back if gh
    cannot start."""
    pending, started = os.path.join(folder, "pending"), os.path.join(folder, "started")
    os.rename(pending, started)
    try:
        p = subprocess.Popen([gh, *args], stdin=None if feed is None else subprocess.PIPE,
                             stdout=subprocess.PIPE if link else None, close_fds=False)
    except OSError:
        os.rename(started, pending)
        raise
    reply = p.communicate(feed)[0] or b""
    if link:
        sys.stdout.buffer.write(reply)
        sys.stdout.flush()
    return p.returncode if p.returncode >= 0 else 128 - p.returncode, reply


def main(argv: list[str]) -> int:
    return _main(*argv)


def _main(gh: str, identity: str, folder: str, *args: str) -> int:
    """``folder`` is the private folder gh-post.sh made. Until this program removes its
    file ``pending``, gh-post.sh takes this program's end for a failure."""
    shared = _beside("gh-command")
    command = shared.read(list(args))
    with open(identity, encoding="utf-8") as f:
        who = json.load(f)
    post = Post(gh, command, shared, who, Sources(command, folder))
    why, typed = "", False
    try:
        if not command.has("help", "-h"):
            post.read()
        sent = post.command_line()
    except Unreadable as exc:
        sent, why, typed = post.sources.args(), str(exc), True
    except Lost as exc:
        _say(f"nothing was sent: {exc}")
        _remove(os.path.join(folder, "pending"))  # gh-post.sh sends nothing either
        return 1
    if post.kind:
        problem = _record([_event("github_post", who, post.data(), f"ev_{post.hex}")], waits=True)
        if problem:
            _say(f"this post's record is not on the Plane: {problem}")
    code, reply = _run(gh, sent, post.sources.feed, bool(post.kind) and not post.link, folder)
    why = (why or post.unsigned) if code == 0 else ""
    if why:
        _say(f"this went out as gh was given it, unchecked for mentions{', unsigned' if post.kind else ''}: {why}"
             if typed else f"this went out without a signature: {why}")
    missing = post.mentions.missing and post.mentions.used
    if missing:
        _say(f"no list of bot names at {post.mentions.bots_file}, so a bot name on the mention allowlist is not rewritten")
    try:
        _afterwards(post, who, code, reply, why, missing)
    except Exception as exc:  # the post is out, and its answer stands
        _say(f"this post's record is not complete: {type(exc).__name__}: {exc}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
