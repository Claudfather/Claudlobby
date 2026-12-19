"""Sign the GitHub posts a bot makes with ``gh``, and record each one on the Plane.

The composed ``tools/gh`` wrapper passes a command that may post through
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
  1. read what it posts, through the reader the public-write guard uses
     (``gh-command.py``);
  2. apply the signature and the mention rule (``mention-rewrite.py``) to the final
     text, in one pass, and show that text to the public-write guard when the bot
     has it, since the hook ran before this text existed;
  3. record ``github_post``: the ID, the bot, its open tasks, the repository and
     the kind of post, never its text;
  4. run the same ``gh``, with the login it already has;
  5. record ``github_post_sent``, the ID and the post's link, after the bot has its
     answer. When the reply held no link, the post is looked up by its hidden ID.

A post is never lost to signing. What this file cannot read goes out as typed and is
reported once, and so does a command that meets a bug here: ``gh-post.sh`` sends it
when this program ends without saying that gh has started. The one thing that stops a
post is the public-write guard, the bot's own setting, refusing its text.

An edit keeps the post's signature, the first author's, and adds none to a post that
had none. The record says who made the edit.
"""

from __future__ import annotations

import sys

if __name__ == "__main__":  # the folder that holds the package, never the package's own files
    sys.path[0] = __file__.rsplit("/", 2)[0]

import functools  # noqa: E402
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
_DRY_RUN = re.compile(
    r"title:\t(?P<title>[^\n]*)\n(?:.*\n)*?maintainerCanModify:\t(?:true|false)\nbody:\n(?P<body>.*)\Z",
    re.DOTALL,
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
_GRAPHQL_POST = re.compile(
    r"\b(?:add|create|update|submit)"
    r"(?:Comment|Issue|IssueComment|PullRequest|PullRequestReview\w*)\s*\("
)


class Unreadable(Exception):
    """This command posts, in a form this file does not read. Its text says which."""


class Refused(Exception):
    """The bot's public-write guard refused the text."""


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
    """The text ending in exactly this signature, none when it is empty. A code block
    left open is closed first, or the signature would be part of the code."""
    text = unsigned(text)
    if not signature:
        return text
    close = _fences(text)[1]
    if close:
        text = text.rstrip("\n") + "\n" + close
    text = text.rstrip()
    return f"{text}\n\n{signature}" if text else signature


# --- what the post goes through ----------------------------------------------------------


class Mentions:
    """The mention rule, with the lists its hook reads. Without the list of bot names
    the hook passes a call and reports it, and so does this."""

    def __init__(self):
        host = Path(os.environ.get("CLAUDLOBBY_ROOT", "")) / "runtime" / "_host"
        bots = os.environ.get("GH_MENTION_HANDLES_FILE") or str(host / "bot-handles")
        self._rules = _beside("mention-rewrite") if os.access(bots, os.R_OK) else None
        if self._rules:
            self._bots = self._rules._load(bots)
            self._allowed = self._rules._load(
                os.environ.get("GH_MENTION_ALLOWLIST_FILE") or str(host / "mention-allowlist"))

    def __call__(self, text: str) -> str:
        return self._rules.rewrite(text, self._bots, self._allowed) if self._rules else text


def _refusal(repo: tuple[str, str] | None, title: str | None, body: str) -> str:
    """Why the bot's public-write guard refuses this text, empty when it does not. It is
    the guard's own hook, asked about a GitHub write that holds the text."""
    if repo == ("", ""):
        return ""  # not github.com
    owner, name = repo or (None, None)
    call = {"tool_name": "mcp__github__gh_post",
            "tool_input": {"owner": owner, "repo": name, "title": title or "", "body": body}}
    answer = subprocess.run([str(_NATIVE / "public-write-guard.sh")], input=json.dumps(call),
                            stdout=subprocess.PIPE, text=True).stdout
    if not answer.strip():
        return ""
    return json.loads(answer)["hookSpecificOutput"]["permissionDecisionReason"].replace("mcp gh_post: ", "", 1)


# --- one post ------------------------------------------------------------------------------


class Post:
    """One ``gh`` command that writes a post, and what it will send instead."""

    def __init__(self, gh: str, command, shared, who: dict, stdin):
        self.gh, self.command, self.shared, self.who, self._stdin = gh, command, shared, who, stdin
        self.hex = uuid.uuid4().hex
        self.id = f"gp_{self.hex}"
        self.kind = ""
        self.body: str | None = None  # the text as given, None when the command gives none
        self.title: str | None = None
        self.edits: str | None = None  # the ID of the post an edit changes
        self.link = ""  # an edit knows it before it is made
        self.unsigned = ""  # why a post that is recorded went out without a signature

    @functools.cached_property
    def repo(self) -> tuple[str, str] | None:
        return self.shared.repository(self.command, os.getcwd(), os.environ.get("GH_REPO"))

    @property
    def repo_name(self) -> str:
        return "/".join(self.repo or ()).strip("/")

    @property
    def is_edit(self) -> bool:
        return self.kind.endswith(" edit")

    def read(self) -> bool:
        """Whether the command writes a post. Raises Unreadable when it does in a way
        this file cannot follow."""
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

    def _editing(self, body: str, link: str) -> None:
        self.link = link or ""
        kept = signatures(body or "")
        self.signature = kept[-1].group(0).rstrip() if kept else ""
        self.edits = kept[-1].group(1) if kept else None

    def _sign_as_new(self) -> None:
        self.signature = (f"— {self.who['name']}, {self.who['role']}\n"
                          f"<!-- claudlobby:{self.id} -->")

    # gh's own verbs

    def _read_verb(self) -> bool:
        c = self.command
        self.kind = _POST_VERBS.get((c.group, c.verb), "")
        if not self.kind or c.has("help", "-h", "web", "-w", "dry-run", "delete-last"):
            return False
        title, source = c.values("title"), c.body()
        self.title = os.fsencode(title[-1]).decode("utf-8", "replace") if title else None
        if self.is_edit and source is None and self.title is None:
            return False  # labels, reviewers and the like
        if c.has("editor", "-e") or c.given("recover"):
            raise Unreadable("its text comes from an editor or a saved draft")
        if source is not None:
            self.body = self._text(*source)
        if self.kind == "pr create" and c.has("fill", "-f", "fill-first", "fill-verbose"):
            self._read_filled()
        if self.body is None and not self.is_edit and not (self.kind == "review" and c.has("approve", "-a")):
            raise Unreadable("it names no body")
        if not (self.body or "").strip() and (
            self.kind == "comment" or self.kind == "review" and not c.has("approve", "-a")
        ):
            raise Unreadable("its body is empty")  # gh refuses it, and says so
        if c.has("edit-last"):
            self._read_last_comment()
        elif self.is_edit and self.body is not None:
            if len(c.words) > 1:
                raise Unreadable("one body goes to several posts")
            now = json.loads(self._ask(c.group, "view", *self._target(), "--json", "body,url"))
            self._editing(now["body"], now["url"])
        else:
            self._sign_as_new()
        return True

    def _target(self) -> list[str]:
        """The arguments that name the post: its number, URL or branch, and ``-R``."""
        repo = self.command.values("repo")
        return [w for _, w in self.command.words[:1]] + (["-R", repo[-1]] if repo else [])

    def _read_filled(self) -> None:
        """``--fill``: gh writes the title and the body from the commits. It says what they
        would be when asked for a dry run."""
        said = _DRY_RUN.search(self._ask(*self.command.args, "--dry-run"))
        if not said:
            raise Unreadable("`gh pr create --dry-run` did not show the text --fill gives it")
        self.title = said["title"] if self.title is None else self.title
        self.body = said["body"][:-1] if self.body is None else self.body

    def _read_last_comment(self) -> None:
        c = self.command
        comments = json.loads(self._ask(c.group, "view", *self._target(), "--json", "comments"))["comments"]
        mine = [one for one in comments if one.get("viewerDidAuthor")]
        if mine:
            self.kind = "comment edit"
            self._editing(mine[-1]["body"], mine[-1]["url"])
        else:  # with --create-if-none a new comment, otherwise gh refuses
            self._sign_as_new()

    # gh api

    def _read_api(self) -> bool:
        c = self.command
        fields, inputs = c.fields(), c.values("input")
        method = (c.values("method") or ["POST" if fields or inputs else "GET"])[-1].upper()
        if method not in ("POST", "PATCH", "PUT"):
            return False
        if c.endpoint() == "graphql":
            text = "\n".join([f"{f.key}={self._value(f)}" for f in fields] + [self._file(i) for i in inputs])
            if _GRAPHQL_POST.search(text) and re.search(r"\bbody\b", text):
                raise Unreadable("it posts through GraphQL")
            return False
        path = _REPO_PATH.fullmatch(c.endpoint())
        self.kind = next((kind for pattern, kind in _POST_ENDPOINTS
                          if path and pattern.fullmatch(path.group(1))), "")
        if not self.kind:
            return False
        self.document = None
        if inputs:
            try:
                self.document = json.loads(self._file(inputs[-1]))
            except ValueError:
                raise Unreadable("its --input is not JSON") from None
            if not isinstance(self.document, dict):
                raise Unreadable("its --input is not a JSON object")
            self.title, self.body = (
                self.document[k] if isinstance(self.document.get(k), str) else None for k in ("title", "body"))
        else:
            self.title, self.body = (self._field(fields, k) for k in ("title", "body"))
        if self.is_edit and self.body is None and self.title is None:
            return False  # labels, a state, a base branch
        if self.kind in ("comment", "review comment") and not (self.body or "").strip():
            raise Unreadable("its body is empty")  # GitHub refuses it, and says so
        if self.is_edit and self.body is not None:
            endpoint = re.sub(r"/events/?(?=$|\?)", "", c.endpoint())
            host = [a for h in c.values("hostname")[-1:] for a in ("--hostname", h)]
            now = json.loads(self._ask("api", endpoint, *host))
            self._editing(now.get("body"), now.get("html_url"))
        else:
            self._sign_as_new()
        return True

    def _field(self, fields: list, key: str) -> str | None:
        found = [f for f in fields if f.key == key]
        if not found:
            return None
        f = found[-1]
        if not f.raw and f.value[:1] != "@" and re.search(r"\{(?:owner|repo|branch)\}", f.value):
            raise Unreadable(f"gh fills in a placeholder in its {key}")
        return self._value(f)

    def _value(self, field) -> str:
        if field.raw or field.value[:1] != "@":
            return self._text("text", field.value)
        return self._file(field.value[1:])

    # what goes out

    def command_line(self) -> tuple[list[str], bytes | None]:
        """The arguments to run gh with, and its standard input: the same command, with
        the final text in place of the one given."""
        mentions = Mentions()
        title = None if self.title is None else mentions(self.title)
        body = None
        if self.body is not None or not self.is_edit:
            body = mentions(with_signature(self.body or "", self.signature))
            plain = mentions(unsigned(self.body or ""))
            if self.signature and len(body) > MAX_BODY:
                body, self.unsigned = plain, f"with it the body is over GitHub's {MAX_BODY} characters"
            if self.who.get("public_write_guard"):
                why = _refusal(self.repo, title, body)
                if why and body != plain and not _refusal(self.repo, title, plain):
                    body, self.unsigned = plain, "the host's public-write list holds a word of it"
                elif why:
                    raise Refused(why)
        c = self.command
        if c.group != "api":
            drop = c.given("title") + (c.given("body", "body-file") if body is not None else [])
            add = [] if title is None else [f"--title={title}"]
            if body is not None:
                add += ["--body-file", "-"]
            return c.rebuilt(drop, add), None if body is None else body.encode()
        if self.document is not None:
            said = _mentions_within(mentions, self.document)
            said.update({k: v for k, v in (("title", title), ("body", body)) if v is not None})
            return c.rebuilt(c.given("input"), ["--input", "-"]), json.dumps(said).encode()
        drop = [f.flag for f in c.fields() if f.key in ("title", "body")]
        add = [] if title is None else ["-f", f"title={title}"]
        if body is not None:
            add += ["-F", "body=@-"]
        return c.rebuilt(drop, add), None if body is None else body.encode()

    # its records

    def data(self) -> dict:
        out = {"id": self.id, "kind": self.kind, "repo": self.repo_name, "tasks": _open_tasks(self.who)}
        if self.is_edit:
            out["edits"] = self.edits
        return out

    def find(self) -> str:
        """The link of a post whose reply held none: the newest post that carries its ID."""
        if self.unsigned or self.is_edit:
            return ""
        repo = self.repo_name or "{owner}/{repo}"  # gh knows a checkout this file cannot name
        newest = "sort=created&direction=desc&per_page=100"
        if self.kind == "review":
            number = re.search(r"pulls/(\d+)/", self.command.endpoint())
            number = number.group(1) if number else json.loads(
                self._ask("pr", "view", *self._target(), "--json", "number"))["number"]
            asked = ["--paginate", f"repos/{repo}/pulls/{number}/reviews?per_page=100"]
        else:
            asked = [{"comment": f"repos/{repo}/issues/comments?{newest}",
                      "review comment": f"repos/{repo}/pulls/comments?{newest}"}.get(
                          self.kind, f"repos/{repo}/issues?state=all&{newest}")]
        text, pages, at = self._ask("api", *asked).strip(), [], 0
        while at < len(text):  # --paginate may print one array a page
            page, at = json.JSONDecoder().raw_decode(text, at)
            pages += page
            at += len(text[at:]) - len(text[at:].lstrip())
        return next((p["html_url"] for p in pages if self.id in (p.get("body") or "")), "")


def _mentions_within(mentions: Mentions, value, key: str = ""):
    """A request document with the mention rule applied to every title and body in it."""
    if isinstance(value, dict):
        return {k: _mentions_within(mentions, v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_mentions_within(mentions, v, key) for v in value]
    return mentions(value) if isinstance(value, str) and key in ("title", "body") else value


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


def _record(event: str, who: dict, data: dict, event_id: str | None = None, waits: bool = False) -> str:
    """Record one event through the runtime's recording adapter. Returns what went wrong,
    empty when the Plane has it. No GitHub token reaches the programs this starts."""
    from claudlobby.plane.fleet_events import fleet_event_request

    row = fleet_event_request(event, fleet=who["fleet"], subject_kind="actor",
                              subject=f"bot:{who['fleet']}/{who['bot']}", source="github-signature",
                              data=data, event_id=event_id)
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env["PLANE_EMIT_CLASS"] = "hook" if waits else "background"
    p = subprocess.run([str(_NATIVE / "plane-emit.sh")], input=json.dumps({"events": [row]}), env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
    if p.returncode == 6:
        return "it waits on this computer until the Plane is back"
    said = p.stderr.strip().splitlines()
    return "" if p.returncode == 0 else said[-1] if said else f"plane-emit.sh exit {p.returncode}"


def _afterwards(who: dict, work) -> None:
    """Do this once the bot has its answer, in a process that holds none of its files."""
    if os.fork():
        return
    try:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.closerange(3, 64)
        work()
    except Exception as exc:
        _record("script_error", who, {"script": "github_signature.py", "exit_code": 1, "message":
                f"a post went out and its link was not recorded: {type(exc).__name__}: {exc}"})
    finally:
        os._exit(0)


# --- the command ---------------------------------------------------------------------------


def _say(line: str) -> None:
    print(f"gh: {line}", file=sys.stderr, flush=True)


def _run(gh: str, args: list[str], stdin: bytes | None) -> tuple[int, bytes]:
    """Run gh and say that it has started, so that the caller does not send it again."""
    p = subprocess.Popen([gh, *args], stdin=None if stdin is None else subprocess.PIPE,
                         stdout=subprocess.PIPE)
    os.write(_STARTED_FD, b"started")
    os.close(_STARTED_FD)
    reply = p.communicate(stdin)[0]
    sys.stdout.buffer.write(reply)
    sys.stdout.flush()
    return p.returncode if p.returncode >= 0 else 128 - p.returncode, reply


def main(argv: list[str]) -> int:
    gh, identity, *args = argv
    shared = _beside("gh-command")
    held: list[bytes] = []

    def stdin() -> bytes:
        if not held:
            held.append(sys.stdin.buffer.read())
        return held[0]

    with open(identity, encoding="utf-8") as f:
        who = json.load(f)
    post, why = Post(gh, shared.read(args), shared, who, stdin), ""
    sent, stream = args, None
    try:
        is_post = post.read()
        if is_post:
            sent, stream = post.command_line()
    except Unreadable as exc:
        is_post, why = False, str(exc)
    except Refused as exc:
        _say(f"this post was not sent. {exc}")
        os.write(_STARTED_FD, b"started")
        return 1
    if is_post:
        problem = _record("github_post", who, post.data(), event_id=f"ev_{post.hex}", waits=True)
        if problem:
            _say(f"this post's record is not on the Plane: {problem}")
    else:
        stream = held[0] if held else None
    code, reply = _run(gh, sent, stream)
    why = (why or post.unsigned) if code == 0 else ""
    if why:
        _say(f"this post went out without a signature: {why}")

    def note() -> None:
        link = (post.link or _link_in(reply)) if code == 0 else ""
        if is_post and not link:
            try:
                link = post.find()
            except Unreadable:
                pass  # GitHub cannot be asked: the record keeps the ID, and no link
        if is_post and link:
            _record("github_post_sent", who, {"id": post.id, "link": link})
        if why:
            _record("github_post_unsigned", who, {"id": post.id if is_post else None, "kind": post.kind,
                                                  "repo": post.repo_name, "link": link, "reason": why})

    if is_post or why:
        try:
            _afterwards(who, note)
        except OSError as exc:  # no process for it: the post is out, and its answer stands
            _say(f"this post's link is not recorded: {exc}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
