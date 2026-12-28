#!/usr/bin/env python3
"""The composed tools/gh wrapper driven through the real gh, with a fake GitHub.

    .venv/bin/python harness/gh-wrapper-real-gh.py

macOS. Composes one worker bot's tools/ from this checkout and runs each command
below twice in bash under the installed gh: once with gh itself first on PATH, once
with the wrapper first. A text comes from the command, a file, a pipe, a heredoc,
/dev/stdin, <(…) or a FIFO, each of which gh or the signer can read only once, some
under a file-size limit that stops the signer's copy of a long text.
gh sends every request over plain HTTP to a Unix socket (its `http_unix_socket`
setting) where this script answers as GitHub, with fixed answers that do not echo
what they were sent. Each run has a private HOME and GH_CONFIG_DIR, a fake
GH_TOKEN and PLANE_EMIT_DISABLED=1, and runs under sandbox-exec with outbound IP
refused, so nothing it does can leave the computer.

For each command it checks what the fake GitHub received through the wrapper
against what it received from gh alone: exactly one signature (none for a
release; an edit keeps the one the post had), each mention outside code
rewritten, the rest of the text byte for byte (before a signature, less the
trailing blank space the signer trims), and every other field of the request
the same; a request body that is not JSON byte for byte; then that gh's exit
status, standard output and standard error are the same as without the wrapper,
less the one line the signer says when it cannot read a form. Where two texts read
once have no copy, the wrapper must send nothing, fail and say so. A command gh alone
cannot complete fails: the fake's answer for it is wrong.

A second bot has a `github` line with three logins, each a made-up token: this computer's
own sign-in in GH_CONFIG_DIR, the App's (a stand-in mints it) and a saved key. For each of
its commands every request must carry the token of the login that the line names, also where
GitHub refuses it, while the environment has another one in GH_TOKEN. Each post must be
signed with the bot's name and role, whichever login it has. Where that login has no token,
or the owner can't be told, the wrapper must send nothing, fail and say why. That bot's git
is asked for its login too, which for this computer's sign-in comes from that gh.

Exit 0 when every check held, 1 when one failed (each is named), 2 when gh,
sandbox-exec or the socket setting is missing; it tries no other way to GitHub.
"""

from __future__ import annotations

import json
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from claudlobby import composer  # noqa: E402
from claudlobby.config import BotConfig, ConnectorEntry, FleetConfig  # noqa: E402
from claudlobby.github_login import APP, COMPUTER, Login  # noqa: E402
from claudlobby.paths import Paths  # noqa: E402
from claudlobby.standalone.resources import PackageResources  # noqa: E402

NO_NETWORK = "(version 1)\n(allow default)\n(deny network-outbound (remote ip))\n"
TEXT = ("Ready for @laura and @someone, cc @octoteam.\n\nKeep `@inline` and this block:\n\n"
        "```\n@fenced stays\n```\n\nA tab\there, trailing spaces   \nCafé ☕ — the end.\n")
TITLE = "Reader fix for @laura"
DEFUSED = {"@laura": "`laura`", "@someone": "`someone`"}  # @octoteam is on the allowlist
KEPT = "gp_" + "a" * 32
SIGNATURE = re.compile(r"\n\n— Laura, worker\n<!-- claudlobby:(gp_[0-9a-f]{32}) -->\Z")
MARKS = re.compile(r"<!-- claudlobby:gp_[0-9a-f]{32} -->")
PLAIN = "Plain notes, no handles.\n\nA tab\there, trailing spaces   \nCafé ☕ — the end.\n"
FIFO = 'rm -f p && mkfifo p && { printf %s "$TEXT" >p & } && '
LIMIT = "ulimit -S -f 2; "  # 2,048 bytes a file: the signer's copy of $LONG fails
# (a bash command, with $TEXT, $TITLE, $PLAIN, $LONG and $LONGPLAIN set; the signature it must carry:
# "new", "kept", None for none, "bytes" for a request body that is not JSON, which goes out as read,
# or "nothing" for a command the wrapper must not send)
COMMANDS = [
    ('gh pr create -R octo/repo --head feature --base main --title "$TITLE" --body "$TEXT"', "new"),
    ('gh pr comment 5 -R octo/repo --body "$TEXT"', "new"),
    ('gh pr review 5 -R octo/repo --comment --body "$TEXT"', "new"),
    ('gh issue create -R octo/repo --title "$TITLE" --body "$TEXT"', "new"),
    ('gh issue comment 7 -R octo/repo --body "$TEXT"', "new"),
    ("gh issue edit 7 -R octo/repo --body-file body.md", "kept"),
    ("gh release create v1 -R octo/repo --notes-file body.md", None),
    ("gh api repos/octo/repo/issues/7/comments -F body=@body.md", "new"),
    ("gh api repos/octo/repo/pulls/5/reviews --input review.json", "new"),
    # read once: a text without mentions must reach GitHub whole, unchanged
    ('printf %s "$PLAIN" | gh release create v1 -R octo/repo --notes-file -', None),
    ('printf %s "$PLAIN" | gh release create v1 -R octo/repo --notes-file /dev/stdin', None),
    ('gh release create v1 -R octo/repo --notes-file <(printf %s "$PLAIN")', None),
    ('printf %s "$TEXT" | gh issue edit 7 -R octo/repo --body-file -', "kept"),
    (f"gh issue comment 7 -R octo/repo --body-file - <<'EOF'\n{TEXT}EOF", "new"),
    ('printf %s "$TEXT" | gh api repos/octo/repo/issues/7/comments -F body=@/dev/stdin', "new"),
    ('gh issue comment 7 -R octo/repo --body-file <(printf %s "$TEXT")', "new"),
    (FIFO + "gh issue comment 7 -R octo/repo --body-file p", "new"),
    (FIFO + "gh release create v1 -R octo/repo --notes-file p", None),
    ("cat review.json | gh api repos/octo/repo/pulls/5/reviews --input -", "new"),
    ("cat blob | gh api repos/octo/repo/issues/7/comments --input -", "bytes"),
    # no copy can be written: the text read still reaches GitHub whole, or nothing is sent
    (LIMIT + 'printf %s "$LONG" | gh issue comment 7 -R octo/repo --body-file -', "new"),
    (LIMIT + 'printf %s "$LONG" | gh issue edit 7 -R octo/repo --body-file -', "kept"),
    (LIMIT + 'gh release create v1 -R octo/repo --notes-file <(printf %s "$LONGPLAIN")', None),
    (LIMIT + FIFO.replace("$TEXT", "$LONG") + "gh issue comment 7 -R octo/repo --body-file p", "new"),
    (LIMIT + 'gh api repos/octo/repo/issues -F title=@<(printf %s "$LONG") -F body=@<(printf %s "$LONG")',
     "nothing"),
]
# The second bot's line, the token of each login, and for each command the login it must have, or else what the wrapper says
LINE = ConnectorEntry("github", server=False, login=COMPUTER, owners={
    "OneOrg": APP, "TwoOrg": Login("key", "TWO_KEY"), "NoValue": Login("key", "NO_VALUE_KEY")})
TOKENS = {"computer": "made-up-sign-in-of-this-computer", "app": "made-up-token-of-the-app", "key": "made-up-saved-key"}
SAY = "gh issue comment 7 --body hi"
LOGINS = [
    (f"{SAY} -R Other/repo", "computer"),
    (f"{SAY} -R OneOrg/repo", "app"),
    (f"{SAY} -R oneorg/repo", "app"),
    (f"{SAY} -R TwoOrg/repo", "key"),
    ("gh api user", "computer"),
    ("gh api repos/OneOrg/repo/issues/7", "app"),
    ("gh api repos/TwoOrg/refuses-the-key", "key"),
    (f"cd of-one && {SAY}", "app"),
    ("cd of-one && gh api graphql -f query='query UserCurrent { viewer { login } }'", "app"),
    (f"cd of-one && {SAY} -R TwoOrg/repo", "key"),
    (f"{SAY} -R NoValue/repo", b"NO_VALUE_KEY has no value here"),
    (f"NO_TOKEN=1 {SAY} -R OneOrg/repo", b"mint failed"),
    (f"cd broken && {SAY}", b"it could not be told whose repository this is about"),
    ("gh search issues --owner OneOrg --repo TwoOrg/repo hi", b"it names several owners (OneOrg, TwoOrg)"),
]
# Whose repository that bot's git asks about, and the login that it must have
GIT = [("Other", "computer"), ("tWOoRG", "key"), ("NoValue", b"NO_VALUE_KEY has no value here")]
UNREAD = "gh: this went out as gh was given it, unchecked for mentions: its --input is not JSON\n"

# GitHub's answers: GraphQL by operation name or mutation field, REST by method and path.
REPO_INFO = {"id": "R_1", "name": "repo", "owner": {"login": "octo"}, "hasIssuesEnabled": True,
             "viewerPermission": "WRITE", "defaultBranchRef": {"name": "main"}, "isPrivate": False}
PR = {"id": "PR_5", "number": 5, "title": "Old title", "url": "https://github.com/octo/repo/pull/5",
      "state": "OPEN", "headRefName": "feature", "baseRefName": "main", "isDraft": False}
ISSUE = {"__typename": "Issue", "id": "I_7", "number": 7, "title": "Old title", "state": "OPEN",
         "url": "https://github.com/octo/repo/issues/7",
         "body": f"Old text.\n\n— Laura, worker\n<!-- claudlobby:{KEPT} -->"}
QUERIES = {
    "RepositoryInfo": {"repository": REPO_INFO},
    "IssueRepositoryInfo": {"repository": REPO_INFO},
    "PullRequestByNumber": {"repository": {"pullRequest": PR}},
    "IssueByNumber": {"repository": {"hasIssuesEnabled": True, "issue": ISSUE}},
    "PullRequestForBranch": {"repository": {"pullRequests": {"nodes": []}}},
    "UserCurrent": {"viewer": {"login": "octo-bot"}},
}
MUTATIONS = {
    "createPullRequest": {"pullRequest": {"id": "PR_9", "number": 9, "url": "https://github.com/octo/repo/pull/9"}},
    "addComment": {"commentEdge": {"node": {"url": "https://github.com/octo/repo/issues/7#issuecomment-1"}}},
    "addPullRequestReview": {"clientMutationId": None},
    "createIssue": {"issue": {"id": "I_8", "number": 8, "url": "https://github.com/octo/repo/issues/8"}},
    "updateIssue": {"__typename": "UpdateIssuePayload"},
}
REST = {
    ("GET", "/repos/TwoOrg/refuses-the-key"): (401, {"message": "Bad credentials"}),
    ("POST", "/repos/octo/repo/issues"): (201, {"number": 8, "html_url": "https://github.com/octo/repo/issues/8"}),
    ("POST", "/repos/octo/repo/releases"): (201, {"id": 1, "tag_name": "v1", "draft": False,
                                                   "html_url": "https://github.com/octo/repo/releases/tag/v1"}),
    ("POST", "/repos/octo/repo/issues/7/comments"): (201, {"id": 21, "html_url":
                                                           "https://github.com/octo/repo/issues/7#issuecomment-21"}),
    ("POST", "/repos/octo/repo/pulls/5/reviews"): (200, {"id": 31, "state": "COMMENTED", "html_url":
                                                         "https://github.com/octo/repo/pull/5#pullrequestreview-31"}),
}


class FakeGitHub(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str):
        self.received: list[dict] = []
        self.lock = threading.Lock()
        super().__init__(path, Handler)

    def get_request(self):
        return self.socket.accept()[0], ("socket", 0)


class Handler(BaseHTTPRequestHandler):
    def _sent(self) -> bytes:
        """The request body. gh streams `--input -` in chunks, with no length."""
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))
        sent = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            sent += self.rfile.read(size)
            self.rfile.readline()
        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
            pass  # trailers
        return sent

    def _answer(self):
        sent = self._sent()
        status, reply, write = 404, {"message": f"the fake GitHub has no answer for {self.command} {self.path}"}, False
        if self.path == "/graphql":
            query = json.loads(sent)["query"]
            name = re.search(r"\b(?:query|mutation)\s+(\w+)", query)
            field = next((f for f in MUTATIONS if re.search(rf"\b{f}\s*\(", query)), None)
            write = query.lstrip().startswith("mutation")
            if write and field:
                status, reply = 200, {"data": {field: MUTATIONS[field]}}
            elif name and name.group(1) in QUERIES:
                status, reply = 200, {"data": QUERIES[name.group(1)]}
            else:
                reply = {"errors": [{"message": f"the fake GitHub has no answer for {name and name.group(1)}"}]}
        else:
            write = self.command != "GET"
            status, reply = REST.get((self.command, self.path), (status, reply))
        try:
            parsed = json.loads(sent) if sent else None
        except ValueError:
            parsed = None
        with self.server.lock:
            self.server.received.append({"method": self.command, "path": self.path, "write": write, "json": parsed,
                                         "bytes": sent, "login": self.headers.get("Authorization")})
        out = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _answer

    def log_message(self, *args):
        pass


def compose(root: Path) -> Path:
    """The tools/ of two worker bots and the second's gitconfig, as the composer writes them, and the folder of both."""
    native = REPO / "claudlobby" / "_runtime_scripts"
    package = PackageResources(library=REPO / "library", voices=REPO / "library" / "voices",
                               templates=REPO / "templates", seeds=REPO, native=native,
                               system_yaml=REPO / "claudlobby" / "system.yaml", artifact_id="harness",
                               source_revision=None, content_sha256="")
    lead = BotConfig(bot_id="lead", name="Lead", expertise=["eng"])
    bot = BotConfig(bot_id="w1", name="Laura", expertise=["eng"])
    second = BotConfig(bot_id="w2", name="Tom", expertise=["eng"], connectors=[LINE])
    fleet = FleetConfig(name="f", service_prefix="p", manager="lead", bots={"lead": lead, "w1": bot, "w2": second})
    for one in bot, second:
        (root / "bots" / one.bot_id).mkdir(parents=True)
        composer.compose_tools(one, fleet, Paths(root, package=package, fleet_dir=root), root / "bots" / one.bot_id)
    composer._operator_gitconfig = lambda: root / "no.gitconfig"  # the person's own stays closed
    (root / "bots" / "w2" / composer.GITCONFIG_FILENAME).write_text(
        composer.compose_bot_gitconfig(second, Paths(root, package=package, fleet_dir=root), fleet.name))
    host = root / "runtime" / "_host"
    host.mkdir(parents=True)
    (host / "bot-handles").write_text("w1\nlaura\n")
    (host / "mention-allowlist").write_text("octoteam\n")
    return root / "bots"


def split(request: dict) -> tuple[dict, dict]:
    """(the request with each body and title taken out, {key: [the texts taken]})."""
    texts: dict[str, list[str]] = {}

    def walk(value):
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if key in ("body", "title") and isinstance(item, str):
                    texts.setdefault(key, []).append(item)
                    out[key] = "<text>"
                else:
                    out[key] = walk(item)
            return out
        return [walk(item) for item in value] if isinstance(value, list) else value

    return {**request, "json": walk(request["json"]), "bytes": None}, texts


def defused(text: str) -> str:
    for handle, safe in DEFUSED.items():
        text = text.replace(handle, safe)
    return text


def judge(signed: str | None, alone, through) -> list[str]:
    """What is wrong with the run through the wrapper, measured against gh alone."""
    if alone[0]:
        return [f"gh alone failed, so the fake GitHub's answer is wrong: {alone[2]!r}"]
    if signed == "nothing":
        sent = [r for r in through[3] if r["write"]]
        return [] if through[0] and not sent and b"nothing was sent" in through[2] else [
            f"exit {through[0]}, {len(sent)} write(s), said {through[2]!r}: wanted a failure, none, and why"]
    said = through[2].replace(UNREAD.encode(), b"", 1) if signed == "bytes" else through[2]
    problems = [f"{what} differs: {a!r} without the wrapper, {b!r} with it"
                for what, a, b in (("exit status", alone[0], through[0]), ("standard output", alone[1], through[1]),
                                   ("standard error", alone[2], said)) if a != b]
    writes = [[r for r in received if r["write"]] for received in (alone[3], through[3])]
    if [len(w) for w in writes] != [1, 1]:
        return problems + [f"writes received: {len(writes[0])} without the wrapper, {len(writes[1])} with it"]
    if signed == "bytes":
        sent = [w[0]["bytes"] for w in writes]
        return problems + ([] if sent[0] == sent[1] and said != through[2] else
                           [f"{len(sent[1])} of {len(sent[0])} bytes, or no line saying why: {through[2]!r}"])
    (rest_alone, texts_alone), (rest_through, texts_through) = split(writes[0][0]), split(writes[1][0])
    if rest_alone != rest_through:
        problems.append(f"the request outside its text differs:\n  {rest_alone}\n  {rest_through}")
    if [len(texts_alone.get("body", [])), len(texts_through.get("body", []))] != [1, 1]:
        return problems + [f"bodies: {texts_alone.get('body')!r} without the wrapper, {texts_through.get('body')!r} with it"]
    for title_alone, title_through in zip(texts_alone.get("title", []), texts_through.get("title", [])):
        if title_through != defused(title_alone):
            problems.append(f"title {title_through!r}, wanted {defused(title_alone)!r}")
    body, wanted = texts_through["body"][0], defused(texts_alone["body"][0])
    if signed is None:
        if body != wanted:
            problems.append(f"body {body!r}, wanted {wanted!r}")
        return problems
    mark = SIGNATURE.search(body)
    if len(MARKS.findall(body)) != 1 or not mark:
        return problems + [f"not exactly one signature at the end: {body!r}"]
    if body[: mark.start()] != wanted.rstrip():
        problems.append(f"text before the signature {body[: mark.start()]!r}, wanted {wanted.rstrip()!r}")
    if (mark.group(1) == KEPT) != (signed == "kept"):
        problems.append(f"signature {mark.group(1)}: an edit keeps {KEPT}, a new post gets a new one")
    return problems


def judge_login(wants: str | bytes, ran) -> list[str]:
    """What is wrong with a command of the second bot: the login of each request, or a failure that sent nothing."""
    code, _, said, received = ran
    if isinstance(wants, bytes):
        return [] if code and not received and wants in said else [
            f"exit {code}, {len(received)} request(s), said {said!r}: wanted a failure, none, and {wants!r}"]
    names = {f"token {token}": login for login, token in TOKENS.items()}
    had = [names.get(request["login"], "another one") for request in received]
    posts = [text for request in received if request["write"] for text in split(request)[1]["body"]]
    return ([] if had and set(had) == {wants} else [f"its requests had the logins {had}, wanted {wants}: {said!r}"]) + [
        f"not signed by Tom, worker: {post!r}" for post in posts if not re.match("hi\n\n— Tom, worker\n<!-- claudlobby:gp_", post)]


def main() -> int:
    gh = shutil.which("gh")
    if gh is None or shutil.which("sandbox-exec") is None:
        print("gh-wrapper-real-gh: needs gh and sandbox-exec (macOS) on PATH", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="ghw.", dir="/tmp") as scratch:
        top = Path(scratch)
        bots = compose(top / "root")
        work, home, config = top / "work", top / "home", top / "gh-config"
        for folder in (work, home, config):
            folder.mkdir()
        (work / "body.md").write_text(TEXT)
        (work / "review.json").write_text(json.dumps({"event": "COMMENT", "body": TEXT}, ensure_ascii=False))
        (work / "blob").write_bytes(bytes(range(256)) * 4)
        for folder, text in (("of-one", '[remote "origin"]\n\turl = git@github.com:OneOrg/repo.git\n'), ("broken", "[broken")):
            subprocess.run(["git", "init", "-q", work / folder], check=True)
            (work / folder / ".git" / "config").write_text(text)
        (config / "hosts.yml").write_text(
            f"github.com:\n    users:\n        person:\n            oauth_token: {TOKENS['computer']}\n"
            f"    oauth_token: {TOKENS['computer']}\n    user: person\n")
        native = top / "claudlobby" / "_runtime_scripts"  # this checkout's, but for what mints the App's token
        native.mkdir(parents=True)
        for real in *(REPO / "claudlobby").iterdir(), *(REPO / "claudlobby" / "_runtime_scripts").iterdir():
            if real.name not in ("_runtime_scripts", "mint-github-token.sh"):
                (top / real.relative_to(REPO)).symlink_to(real)
        (native / "mint-github-token.sh").write_text(f'#!/bin/sh\n[ -z "$NO_TOKEN" ] && echo {TOKENS["app"]}\n')
        (native / "mint-github-token.sh").chmod(0o755)
        server = FakeGitHub(str(top / "github.sock"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        path = f"{Path(gh).parent}:/usr/bin:/bin:/usr/sbin:/sbin"
        env = {"TEXT": TEXT, "TITLE": TITLE, "PLAIN": PLAIN, "LONG": TEXT * 20, "LONGPLAIN": PLAIN * 30,
               "HOME": str(home), "TMPDIR": str(top), "LANG": "en_US.UTF-8", "GH_CONFIG_DIR": str(config),
               "GH_TOKEN": "fake-token-for-a-local-fake-github", "GH_NO_UPDATE_NOTIFIER": "1",
               "GH_TELEMETRY": "0", "GH_PROMPT_DISABLED": "1", "GH_SPINNER_DISABLED": "1",
               "PLANE_EMIT_DISABLED": "1", "CLAUDLOBBY_ROOT": str(top / "root"),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(bots / "w2" / composer.GITCONFIG_FILENAME),
               "GIT_ASKPASS": "/usr/bin/false",
               "CLAUDLOBBY_NATIVE_DIR": str(native), "TWO_KEY": TOKENS["key"], "NO_VALUE_KEY": "", "FLEET_NAME": "f"}

        def run(command: str, bot: str | None = None):
            """``command`` under gh itself, or under the wrapper of ``bot``."""
            server.received.clear()
            try:
                p = subprocess.run(["sandbox-exec", "-p", NO_NETWORK, "/bin/bash", "-c", command], cwd=work,
                                   env={**env, "BOT_ID": bot or "w1", "BOT_DIR": str(bots / (bot or "w1")),
                                        "PATH": f"{bots / bot / 'tools'}:{path}" if bot else path},
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
            except subprocess.TimeoutExpired:
                return -1, b"", b"no answer in 120 seconds", list(server.received)
            return p.returncode, p.stdout, p.stderr, list(server.received)

        code, _, said, _ = run(f"gh config set http_unix_socket {top / 'github.sock'}")
        if code:
            print(f"gh-wrapper-real-gh: setting gh's socket failed: {said.decode(errors='replace')}", file=sys.stderr)
            return 2
        if not run("gh api repos/octo/repo/issues/7")[3]:
            print(f"gh-wrapper-real-gh: {gh} sent nothing to the socket; no other way to GitHub is tried",
                  file=sys.stderr)
            return 2
        failed = 0
        for command, signed in COMMANDS:
            problems = judge(signed, run(command), run(command, "w1"))
            failed += bool(problems)
            name = command.split("\n")[0]
            for word in ("TEXT", "PLAIN", "LONG", "LONGPLAIN"):
                name = name.replace(f'"${word}"', word)
            print(f"{'FAIL' if problems else 'ok  '} {name}" + "".join(f"\n    {p}" for p in problems))
        for command, wants in LOGINS:
            problems = judge_login(wants, run(command, "w2"))
            failed += bool(problems)
            print(f"{'FAIL' if problems else 'ok  '} {command}: {'nothing sent' if isinstance(wants, bytes) else wants}"
                  + "".join(f"\n    {p}" for p in problems))
        for owner, wants in GIT:
            code, out, said, _ = run(f"printf 'url=https://github.com/{owner}/repo.git\\n\\n' | git credential fill", "w2")
            held = code and not out and wants in said if isinstance(wants, bytes) else f"password={TOKENS[wants]}\n".encode() in out
            failed += not held
            print(f"{'ok  ' if held else 'FAIL'} git, for {owner}: {'no login' if isinstance(wants, bytes) else wants}"
                  + ("" if held else f"\n    exit {code}, said {said!r}"))
        server.shutdown()
        print(f"=== {len(COMMANDS) + len(LOGINS) + len(GIT) - failed} passed, {failed} failed ({gh}) ===")
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
