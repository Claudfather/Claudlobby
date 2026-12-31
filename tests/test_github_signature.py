"""#3405, 7a: what a bot sends with `gh` gets the mention rule, and its posts are
signed and recorded.

The composed `tools/gh` wrapper, the real `gh-post.sh`, the real signer and a real
Plane daemon; only `gh` and GitHub are fake (tests/fixtures/fake-gh-posts.py), and
the fake keeps what it receives. Nothing here opens a network connection.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import claudlobby.composer as comp
from claudlobby import review_queries
from claudlobby.config import BotConfig, FleetConfig, GithubAppConfig, ConnectorEntry
from claudlobby.github_login import GH_VARIABLES, WRAPPER_VARIABLES
from claudlobby.plane.daemon import PlaneDaemon, probe_daemon
from tests.conftest import _write_exec, constructed_env, load_lib_module, make_paths
from tests.plane_fixtures import _dispatch
from tests.plane_setup import initialize_plane

REPO = Path(__file__).resolve().parent.parent
NATIVE = REPO / "claudlobby" / "_runtime_scripts"
FAKE = REPO / "tests" / "fixtures" / "fake-gh-posts.py"
FLEET = "f"
MARK = re.compile(r"<!-- claudlobby:(gp_[0-9a-f]{32}) -->")
ENDS = re.compile(r"\n\n— Laura, worker\n<!-- claudlobby:gp_[0-9a-f]{32} -->\Z")
TEXT = "The reader drops the last line.\n\nSee `reader.py`."
PATIENCE_S = 30  # how long a test waits for a record that will come


def fleet_of(bot: BotConfig, manager: str = "lead") -> FleetConfig:
    lead = BotConfig(bot_id="lead", name="Lead", expertise=["eng"])
    return FleetConfig(manager=manager, name=FLEET, service_prefix="p", bots={"lead": lead, bot.bot_id: bot})


class Bot:
    """One bot, its composed wrapper, and a GitHub that stores posts."""

    def __init__(self, tmp: Path, plane_env: dict, *, native: Path = NATIVE, **fields):
        self.root, self.state = Path(plane_env["CLAUDLOBBY_ROOT"]), tmp / "github"
        self.work, fake_bin = tmp / "work", tmp / "bin"
        for d in (self.state, self.work, fake_bin):
            d.mkdir(exist_ok=True)
        _write_exec(fake_bin / "gh", f"#!/bin/sh\nexec {sys.executable} -S {FAKE} \"$@\"\n")
        for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/octo/repo.git"]):
            subprocess.run(["git", "-C", self.work, *args], check=True, env=constructed_env())
        self.native, self.plane_env, self.fake_bin = native, plane_env, fake_bin
        host = self.root / "runtime" / "_host"
        host.mkdir(parents=True, exist_ok=True)
        (host / "bot-handles").write_text("w1\nlaura\n")
        (host / "mention-allowlist").write_text("octoteam\n")
        self.be("w1", **{"name": "Laura", **fields})

    def be(self, bot_id: str, *, manager: str = "lead", **fields) -> None:
        """Compose this bot's wrapper. A second call is a second bot on the computer."""
        bot = BotConfig(bot_id=bot_id, expertise=["eng"], **{"name": bot_id, **fields})
        self.dir = self.root / "bots" / bot_id
        self.dir.mkdir(parents=True, exist_ok=True)
        comp.compose_tools(bot, fleet_of(bot, manager), make_paths(self.root), self.dir)
        self.env = constructed_env(
            PATH=f"{self.dir / 'tools'}:{self.fake_bin}:{os.environ['PATH']}", **self.plane_env,
            CLAUDLOBBY_NATIVE_DIR=self.native, FAKE_GITHUB=self.state, BOT_ID=bot_id,
            FLEET_NAME=FLEET, BOT_DIR=self.dir)

    def gh(self, *args: str, stdin: str | None = None, **env) -> subprocess.CompletedProcess:
        return subprocess.run(["gh", *args], cwd=self.work, capture_output=True, text=True, timeout=120,
                              env={**self.env, **{k: str(v) for k, v in env.items()}},
                              **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}))

    def sh(self, command: str, **env) -> subprocess.CompletedProcess:
        """A command as a bot's Bash tool runs it, the wrapper first on PATH."""
        return subprocess.run(["bash", "-c", command], cwd=self.work, capture_output=True, text=True,
                              timeout=120, stdin=subprocess.DEVNULL, env={**self.env, **env})

    def posts(self) -> list[dict]:
        path = self.state / "posts.json"
        return json.loads(path.read_text()) if path.exists() else []

    def seed(self, body: str, kind: str = "issue", on: int | None = None, login: str = "owner") -> dict:
        n = len(self.posts()) + 1
        what = {"comment": f"#issuecomment-{n}", "review": f"#pullrequestreview-{n}",
                "review comment": f"#discussion_r{n}"}.get(kind, "")
        page = "issues" if kind in ("issue", "comment") else "pull"
        post = {"n": n, "kind": kind, "repo": "octo/repo", "on": on, "title": "Old title", "body": body,
                "login": login, "html_url": f"https://github.com/octo/repo/{page}/{on or n}{what}"}
        (self.state / "posts.json").write_text(json.dumps(self.posts() + [post]))
        return post

    def calls(self) -> list[dict]:
        path = self.state / "calls.jsonl"
        return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []

    def received(self) -> list[dict]:
        """Every text each call to the fake read, from its command, a file or standard input."""
        path = self.state / "received.jsonl"
        return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []

    def rows(self, event: str) -> list[dict]:
        readers = load_lib_module("plane-readers")
        try:
            conn = readers.connect(str(self.root))
            return [r["data"] for r in readers.fleet_events(conn, FLEET, event_type=event)]
        except (readers.PlaneUnreachable, sqlite3.Error):
            return []

    def wait_for(self, event: str, count: int = 1) -> list[dict]:
        """The rows of one kind, once the process that writes them has finished."""
        end = time.monotonic() + PATIENCE_S
        while len(rows := self.rows(event)) < count and time.monotonic() < end:
            time.sleep(0.05)
        assert len(rows) == count, (event, rows)
        return rows


class Plane:
    def __init__(self, root: Path, socket: Path):
        self.root, self.socket = root, socket
        self.daemon = self.thread = None

    def start(self) -> None:
        self.daemon = PlaneDaemon(self.root, socket_override=self.socket, drain_interval=0.2)
        self.thread = threading.Thread(target=lambda: self.daemon.serve(install_signals=False), daemon=True)
        self.thread.start()
        end = time.monotonic() + 10
        while not self.socket.exists() and time.monotonic() < end:
            time.sleep(0.02)
        assert self.socket.exists(), "the test's Plane daemon did not start"

    def before_each_answer(self, wait) -> None:
        """Make a running Plane slow: it calls ``wait`` before it reads each request."""
        handle = self.daemon._handle

        def late(conn):
            wait()
            return handle(conn)

        self.daemon._handle = late

    def stop(self) -> None:
        if self.daemon:
            self.daemon.stop()
            self.thread.join(timeout=10)
            self.daemon = None


@pytest.fixture
def stopped_plane(tmp_path, scratch_plane_env):
    root = tmp_path / "root"
    (root / "state" / "plane").mkdir(parents=True)
    (root / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    initialize_plane(root)
    plane = Plane(root, scratch_plane_env.socket_dir() / "s")
    plane.env = scratch_plane_env(root, socket=plane.socket)
    yield plane
    plane.stop()


@pytest.fixture
def plane(stopped_plane):
    """A running Plane that may take its time. A bot's record gets one second, which a
    busy runner can outlast, and these tests are about what is recorded. A test about a
    slow or absent Plane starts from ``stopped_plane``, which keeps the bot's limit."""
    stopped_plane.start()
    stopped_plane.env |= dict.fromkeys((
        "PLANE_SOCKET_DEADLINE_HOOK_S", "PLANE_SOCKET_DEADLINE_BACKGROUND_S",
        "FLEET_EVENT_EMIT_TIMEOUT_S"), str(PATIENCE_S))  # the last is for what gh-post.sh reports
    return stopped_plane


@pytest.fixture
def bot(tmp_path, plane):
    return Bot(tmp_path, plane.env)


def seeded(bot: Bot) -> None:
    """Issue 1, pull request 2, and on them a comment 3, a review 4 and a review comment 5."""
    for args in (("", "issue"), ("", "pr"), ("", "comment", 1), ("", "review", 2), ("", "review comment", 2)):
        bot.seed(*args)


# --- every form carries one signature and has one record ------------------------------------

R = "repos/octo/repo"
# (arguments, kind of post, standard input); @BODY is a file holding TEXT, @JSON one holding a request
FORMS = [
    (["pr", "create", "--title", "T", "--body", TEXT], "pr create", None),
    (["pr", "new", "-t", "T", "-b", TEXT], "pr create", None),
    (["-R", "octo/repo", "pr", "create", "-t", "T", f"-b{TEXT}"], "pr create", None),
    (["pr", "-R", "octo/repo", "create", "-t", "T", f"-db={TEXT}"], "pr create", None),
    (["pr", "create", "-t", "T", "--body-file", "@BODY"], "pr create", None),
    (["pr", "create", "-t", "T", "--body-file", "-"], "pr create", TEXT),
    (["issue", "create", "-t", "T", f"--body={TEXT}"], "issue create", None),
    (["issue", "create", "-t", "T", "-F", "@BODY"], "issue create", None),
    (["issue", "create", "-t", "T", "-F-"], "issue create", TEXT),
    (["issue", "comment", "1", "--body", TEXT], "comment", None),
    (["issue", "comment", "https://github.com/octo/repo/issues/1", "--body-file=@BODY"], "comment", None),
    (["issue", "comment", "1", "-F", "-"], "comment", TEXT),
    (["pr", "comment", "2", "-b", TEXT], "comment", None),
    (["pr", "comment", "2", "-F@BODY"], "comment", None),
    (["pr", "comment", "2", "--body-file=-"], "comment", TEXT),
    (["pr", "review", "2", "--comment", "-b", TEXT], "review", None),
    (["pr", "review", "2", "-r", "-F", "@BODY"], "review", None),
    (["pr", "review", "2", "-aF", "-"], "review", TEXT),
    (["api", f"{R}/issues", "-f", "title=T", "-f", f"body={TEXT}"], "issue create", None),
    (["api", f"{R}/pulls", "-ftitle=T", "-F", "body=@@BODY", "-f", "head=side", "-f", "base=main"], "pr create", None),
    (["api", "repos/{owner}/{repo}/issues/1/comments", f"--raw-field=body={TEXT}"], "comment", None),
    (["api", "-X", "POST", f"/{R}/issues/1/comments", "-F", "body=@-"], "comment", TEXT),
    (["api", f"https://api.github.com/{R}/issues/1/comments", "--field", "body=@@BODY"], "comment", None),
    (["api", f"{R}/pulls/2/reviews", "--input", "@JSON"], "review", None),
    (["api", f"{R}/pulls/2/reviews", "--input", "-"], "review", json.dumps({"event": "COMMENT", "body": TEXT})),
    (["api", f"{R}/pulls/2/comments", "-f", f"body={TEXT}", "-f", "path=a.py"], "review comment", None),
    (["api", f"{R}/pulls/2/comments/5/replies", "-f", f"body={TEXT}"], "review comment", None),
]


def files(bot: Bot, args: list[str]) -> list[str]:
    (bot.work / "body.md").write_text(TEXT)
    (bot.work / "request.json").write_text(json.dumps({"event": "COMMENT", "body": TEXT}))
    return [a.replace("@BODY", "body.md").replace("@JSON", "request.json") for a in args]


@pytest.mark.parametrize("args, kind, stdin", FORMS, ids=lambda v: " ".join(v)[:48] if isinstance(v, list) else "")
def test_each_form_carries_one_signature_and_has_one_record(bot, args, kind, stdin):
    seeded(bot)
    p = bot.gh(*files(bot, args), stdin=stdin)
    assert p.returncode == 0 and p.stderr == "", p.stderr
    assert len(bot.posts()) == 6
    post = bot.posts()[-1]
    assert post["body"].startswith(TEXT) and ENDS.search(post["body"]), post["body"]
    assert post["body"] == TEXT + ENDS.search(post["body"])[0]
    assert (post["title"] == "T") == kind.endswith("create")
    hidden, = MARK.findall(post["body"])
    sent, = bot.wait_for("github_post_sent")
    recorded, = bot.rows("github_post")
    assert recorded == {"id": hidden, "kind": kind, "repo": "octo/repo", "tasks": []}
    prints_link = kind != "review" or args[0] == "api"  # `gh pr review` prints none
    assert sent == {"id": hidden, "link": post["html_url"] if prints_link else ""}
    assert (post["html_url"] in p.stdout) == prints_link


EDITS = [
    (["pr", "edit", "2", "--body", TEXT], 2, "pr edit", None),
    (["pr", "edit", "--body-file", "@BODY"], 2, "pr edit", None),  # this branch's pull request
    (["pr", "edit", "https://github.com/octo/repo/pull/2", "-F", "-"], 2, "pr edit", TEXT),
    (["issue", "edit", "1", "-t", "T", "-b", TEXT], 1, "issue edit", None),
    (["api", "-X", "PATCH", f"{R}/pulls/2", "-f", f"body={TEXT}"], 2, "pr edit", None),
    (["api", "-XPATCH", f"{R}/issues/1", "--input", "@JSON"], 1, "issue edit", None),
    (["api", "--method=PATCH", f"{R}/issues/comments/3", "-F", "body=@-"], 3, "comment edit", TEXT),
    (["api", "-X", "PUT", f"{R}/pulls/2/reviews/4", "-f", f"body={TEXT}"], 4, "review edit", None),
    (["api", f"{R}/pulls/2/reviews/4/events", "-f", "event=COMMENT", "-f", f"body={TEXT}"], 4, "review edit", None),
    (["api", "-X", "PATCH", f"{R}/pulls/comments/5", "-F", "body=@@BODY"], 5, "review comment edit", None),
]


@pytest.mark.parametrize("args, n, kind, stdin", EDITS, ids=lambda v: " ".join(v)[:48] if isinstance(v, list) else "")
def test_an_edit_by_another_bot_keeps_the_first_signature_and_adds_none(bot, args, n, kind, stdin):
    first = "— Robin, reviewer\n<!-- claudlobby:gp_" + "0" * 32 + " -->"
    for kind_, on in (("issue", None), ("pr", None), ("comment", 1), ("review", 2), ("review comment", 2)):
        bot.seed(f"Robin's text\n\n{first}", kind_, on)
    p = bot.gh(*files(bot, args), stdin=stdin)
    assert p.returncode == 0 and p.stderr == "", p.stderr
    post = bot.posts()[n - 1]
    assert post["body"] == f"{TEXT}\n\n{first}" and post["edited_by"] == "owner"
    assert [x for x in bot.posts() if "edited_by" in x] == [post]
    recorded, = bot.rows("github_post")
    sent, = bot.wait_for("github_post_sent")
    assert (recorded["kind"], recorded["edits"]) == (kind, "gp_" + "0" * 32)
    assert recorded["id"] != recorded["edits"]
    assert sent == {"id": recorded["id"], "link": post["html_url"]}


def test_an_edit_given_the_old_text_with_its_signature_still_has_one(bot):
    bot.gh("issue", "create", "-t", "T", "-b", "First.")
    old = bot.posts()[0]["body"]
    bot.be("w2", name="Robin")
    bot.gh("issue", "edit", "1", "-b", old.replace("First.", "Second."))
    assert bot.posts()[0]["body"] == old.replace("First.", "Second.")


def test_an_edit_of_a_post_without_a_signature_adds_none(bot):
    bot.seed("A person wrote this.")
    assert bot.gh("issue", "edit", "1", "-b", "Better words.").returncode == 0
    assert bot.posts()[0]["body"] == "Better words."
    recorded, = bot.rows("github_post")
    assert recorded["edits"] is None
    bot.wait_for("github_post_sent")


# --- bodies a signature could break ------------------------------------------------------------


@pytest.mark.parametrize("given, before", [
    ("Run it:\n\n```sh\nmake\n```\n", "Run it:\n\n```sh\nmake\n```"),
    ("Run it:\n\n  ~~~~sh\nmake", "Run it:\n\n  ~~~~sh\nmake\n  ~~~~"),  # a code block left open is closed
    ("> — Robin, worker\n> <!-- claudlobby:gp_" + "1" * 32 + " -->\n\nI agree.",) * 2,
    ("```\n— Robin, worker\n<!-- claudlobby:gp_" + "1" * 32 + " -->\n```\n\nThat is the form.",) * 2,
    ("最後の行が消えます。\n\nالسطر الأخير يختفي 🧵",) * 2,
    ("One\r\ntwo\r\n", "One\r\ntwo"),
    ("Pasted.\n\n— Robin, worker\n<!-- claudlobby:gp_" + "1" * 32 + " -->\n", "Pasted."),
], ids=["code block", "open code block", "quoted signature", "signature in code", "other scripts", "crlf", "pasted signature"])
@pytest.mark.parametrize("by", ["flag", "file", "stdin"])
def test_a_body_keeps_its_text_and_ends_in_one_signature(bot, by, given, before):
    bot.seed("")
    (bot.work / "body.md").write_bytes(given.encode())
    source = {"flag": ["-b", given], "file": ["-F", "body.md"], "stdin": ["-F", "-"]}[by]
    p = bot.gh("issue", "comment", "1", *source, stdin=given if by == "stdin" else None)
    assert p.returncode == 0 and p.stderr == "", p.stderr
    body = bot.posts()[-1]["body"]
    assert ENDS.search(body) and body[: ENDS.search(body).start()] == before


@pytest.mark.parametrize("args", [["pr", "create", "-t", "T", "-b", ""], ["issue", "create", "-t", "T", "-F", "-"],
                                  ["pr", "review", "1", "--approve"],
                                  ["api", f"{R}/issues", "-f", "title=T"]])
def test_an_empty_body_becomes_the_signature_alone(bot, args):
    bot.seed("", "pr")
    assert bot.gh(*args, stdin="").returncode == 0
    assert ENDS.fullmatch("\n\n" + bot.posts()[-1]["body"])


def test_a_blank_comment_is_still_refused(bot):
    """GitHub refuses it without the signer, so a signature must not turn it into a post."""
    bot.seed("")
    p = bot.gh("issue", "comment", "1", "-b", " ")
    assert p.returncode == 1 and "cannot be blank" in p.stderr and "signature" not in p.stderr
    assert len(bot.posts()) == 1 and bot.rows("github_post") == []


def test_at_the_length_limit_the_post_goes_out_whole_and_says_it_has_no_signature(bot):
    room = 65536 - len("\n\n— Laura, worker\n<!-- claudlobby:gp_ -->") - 32
    assert bot.gh("issue", "create", "-t", "T", "-F", "-", stdin="é" * room).returncode == 0
    assert len(bot.posts()[0]["body"]) == 65536 and ENDS.search(bot.posts()[0]["body"])
    p = bot.gh("issue", "create", "-t", "T", "-F", "-", stdin="é" * (room + 1))
    assert p.returncode == 0 and p.stderr.count("\n") == 1 and "65536 characters" in p.stderr
    assert bot.posts()[1]["body"] == "é" * (room + 1)
    sent = bot.wait_for("github_post_sent", 2)[-1]
    assert sent == {"id": bot.rows("github_post")[-1]["id"], "link": bot.posts()[1]["html_url"],
                    "reason": "with it the body is over GitHub's 65536 characters"}


# --- who signs -----------------------------------------------------------------------------------


@pytest.mark.parametrize("fields, line", [
    ({"role": "reviewer"}, "— Laura, reviewer"),
    ({"manager": "w1"}, "— Laura, manager"),
    ({}, "— Laura, worker"),
    ({"name": "data-eng"}, "— data-eng, worker"),
    ({"name": "w1"}, "— W1, worker"),
])
def test_the_signature_names_the_bot_and_its_role(bot, fields, line):
    bot.be("w1", **{"name": "Laura", **fields})
    bot.gh("issue", "create", "-t", "T", "-b", "x")
    assert bot.posts()[0]["body"].splitlines()[-2] == line


@pytest.mark.parametrize("fields", [
    {}, {"connectors": [ConnectorEntry("notion")]}, {"connectors": [ConnectorEntry("github-app")]},
    {"github_app": GithubAppConfig()},
])
def test_every_bot_gets_the_wrapper_and_tools_first_on_its_path(tmp_path, fields):
    from tests.conftest import install_real_template

    install_real_template(tmp_path)
    bot = BotConfig(bot_id="w1", name="Laura", expertise=["eng"], **fields)
    comp.compose_tools(bot, fleet_of(bot), make_paths(tmp_path), tmp_path)
    wrapper = (tmp_path / "tools" / "gh").read_bytes()
    assert os.access(tmp_path / "tools" / "gh", os.X_OK) and comp.tool_resolve.COMPOSED_MARK.encode() in wrapper[:200]
    identity = tmp_path / "tools" / comp.GITHUB_SIGNATURE_FILENAME
    assert json.loads(identity.read_text()) == {"bot": "w1", "fleet": FLEET, "name": "Laura", "role": "worker"}
    assert not os.access(identity, os.X_OK)
    assert (b"mint-github-token.sh" in wrapper) == bool(bot.github_app), "only an App bot mints"
    conf = comp.compose_bot_conf(bot, fleet_of(bot), make_paths(tmp_path))
    assert 'export PATH="$BOT_DIR/tools:$PATH"' in conf


# --- the record -----------------------------------------------------------------------------------


def test_the_record_holds_the_task_and_none_of_the_text(bot, test_cli):
    task, _assignment = _dispatch(bot.root, 1, "t-1", "2026-12-18T10:00:00Z", bot="w1")
    assert bot.gh("issue", "create", "-R", "octo/repo", "-t", "Secret title", "-b", "Secret words").returncode == 0
    recorded, = bot.rows("github_post")
    assert recorded["tasks"] == [task]
    bot.wait_for("github_post_sent")
    body = bot.posts()[0]["body"]
    assert task not in body and "t-1" not in body and FLEET not in body.splitlines()[-2].split()
    with sqlite3.connect(bot.root / "state" / "plane" / "plane.db") as conn:
        rows = conn.execute("SELECT detail FROM events WHERE event LIKE 'github_post%'").fetchall()
    assert len(rows) == 2 and not any("Secret" in detail for detail, in rows)


def test_the_hidden_id_finds_the_record(bot):
    """`claudlobby event show ev_<the same digits>` reads this row."""
    bot.gh("issue", "create", "-t", "T", "-b", "x")
    hidden, = MARK.findall(bot.posts()[0]["body"])
    readers = load_lib_module("plane-readers")
    conn = readers.connect(str(bot.root))
    row, = readers.fleet_events(conn, FLEET, event_id=hidden.replace("gp_", "ev_"))
    assert row["type"] == "github_post" and row["bot"] == "w1" and row["data"]["id"] == hidden


def test_the_verdict_task_review_posts_is_signed_recorded_and_found_again(bot, monkeypatch):
    """What a second run looks for on GitHub is what this wrapper left there (#2188)."""
    bot.seed("", "pr")
    for name, value in bot.env.items():
        monkeypatch.setenv(name, str(value))
    text = review_queries.review_text("w1", False, "a" * 40, "Thanks @laura and @octofriend.\n\n```\nleft open")
    sent = review_queries.post_review("octo/repo", 1, "a" * 40, text)
    stored = bot.posts()[-1]
    assert (stored["kind"], stored["html_url"]) == ("review", sent["url"])
    assert ENDS.search(stored["body"]) and "@octofriend" not in stored["body"].replace("`octofriend`", "")
    assert bot.wait_for("github_post_sent")[0]["link"] == sent["url"]
    review_queries.set_status("octo/repo", "a" * 40, "failure", "Laura (a bot) asked for changes", sent["url"])
    assert bot.received()[-1] == {"state": "failure", "context": "Team review", "target_url": sent["url"],
                                  "description": "Laura (a bot) asked for changes"}
    assert len(bot.rows("github_post")) == 1  # a status is no post
    on_github = {"reviews": [{"body": stored["body"], "submittedAt": "2026-12-25T10:00:00Z"}]}
    with sqlite3.connect(bot.root / "state" / "plane" / "plane.db") as conn:
        assert review_queries.posted_review(conn, on_github, f"bot:{FLEET}/w1", text) == on_github["reviews"][0]
        assert review_queries.posted_review(conn, on_github, "bot:another/w1", text) is None


@pytest.mark.parametrize("trouble, stored", [("FAKE_GH_LOSE_REPLY", 1), ("FAKE_GH_OFFLINE", 0)])
def test_a_failed_call_has_a_record_and_no_link_and_is_sent_once(bot, trouble, stored):
    """GitHub may have stored the post even though gh failed: the record says it was sent
    for, and the hidden ID in the post, if there is one, finds it."""
    p = bot.gh("issue", "create", "-t", "T", "-b", "x", **{trouble: 1})
    assert p.returncode == 1 and len(bot.posts()) == stored
    assert len(bot.rows("github_post")) == 1 and len(bot.calls()) == 1
    time.sleep(0.5)  # nothing follows a failed call; a stray record would show by now
    assert bot.rows("github_post_sent") == []


@pytest.mark.parametrize("login", ["owner", "app"])
def test_with_the_plane_stopped_the_post_goes_out_signed_and_its_record_waits(tmp_path, stopped_plane, login):
    bot = Bot(tmp_path, stopped_plane.env)
    p = bot.gh("issue", "create", "-t", "T", "-b", "x", **({"GH_TOKEN": "placeholder"} if login == "app" else {}))
    assert p.returncode == 0 and ENDS.search(bot.posts()[0]["body"])
    assert p.stderr.count("\n") == 1 and "record" in p.stderr, p.stderr
    assert bot.posts()[0]["login"] == login
    stopped_plane.start()
    assert bot.wait_for("github_post")[0]["id"] == MARK.findall(bot.posts()[0]["body"])[0]
    bot.wait_for("github_post_sent")


def test_a_plane_slower_than_a_bot_waits_gets_the_record_later(tmp_path, stopped_plane):
    bot, held, answers = Bot(tmp_path, stopped_plane.env), threading.Event(), threading.Event()
    stopped_plane.start()
    stopped_plane.before_each_answer(lambda: held.set() or answers.wait())
    try:
        # It answers one request at a time, so one that never ends holds the bot's too,
        # and it cannot pick up the waiting record meanwhile.
        with socket.socket(socket.AF_UNIX) as first:
            first.connect(str(stopped_plane.socket))
            assert held.wait(PATIENCE_S)
        p = bot.gh("issue", "create", "-t", "T", "-b", "x")
        assert bot.rows("github_post") == []
    finally:
        answers.set()
    assert p.returncode == 0 and ENDS.search(bot.posts()[0]["body"])
    assert p.stderr == "gh: this post's record is not on the Plane: it waits on this computer until the Plane is back\n"
    bot.wait_for("github_post_sent")
    # The post's record arrives twice, from the waiting ones and from the held request.
    # The Plane takes requests in turn, so an answer now means that it has read both.
    assert probe_daemon(stopped_plane.socket, PATIENCE_S)
    assert [row["id"] for row in bot.rows("github_post")] == MARK.findall(bot.posts()[0]["body"])


def test_the_other_tests_wait_for_a_plane_that_slow(bot, plane):
    plane.before_each_answer(lambda: time.sleep(1.5))
    p = bot.gh("issue", "create", "-t", "T", "-b", "x")
    assert p.returncode == 0 and p.stderr == "", p.stderr
    assert len(bot.rows("github_post")) == 1
    bot.wait_for("github_post_sent")


# --- a broken signer ------------------------------------------------------------------------------


def broken_native(tmp_path: Path, old: str, new: str) -> Path:
    """A copy of the installed files with one line of the signer broken."""
    package = tmp_path / "release" / "claudlobby"
    shutil.copytree(REPO / "claudlobby", package, ignore=shutil.ignore_patterns("__pycache__", "_resources", "static"))
    signer = package / "github_signature.py"
    text = signer.read_text()
    assert text.count(old) == 1, old
    signer.write_text(text.replace(old, new))
    return package / "_runtime_scripts"


@pytest.mark.parametrize("login", ["owner", "app"])
@pytest.mark.parametrize("old, new", [
    ("import uuid  # noqa: E402\n", "import uuid, no_such_module\n"),
    ("        sent = post.command_line()\n", "        raise RuntimeError('broken')\n"),
    ("    code, reply = _run(gh, sent, post.sources.feed, bool(post.kind) and not post.link, folder)\n",
     "    os.abort()\n"),
], ids=["at start", "after reading the text", "just before gh"])
@pytest.mark.parametrize("source", ["-", "<(printf %s \"$G\")"], ids=["stdin", "process substitution"])
def test_when_the_signer_crashes_the_post_goes_out_as_given_and_is_reported_once(tmp_path, plane, login, old, new,
                                                                                 source):
    """A source the signer has read is not read again: gh gets the signer's copy."""
    bot = Bot(tmp_path, plane.env, native=broken_native(tmp_path, old, new))
    given = "Words from standard input.\n\n"
    feed = 'printf %s "$G" | ' if source == "-" else ""
    p = bot.sh(f"{feed}gh issue create -t T -F {source}", G=given,
               **({"GH_TOKEN": "placeholder"} if login == "app" else {}))
    assert p.returncode == 0 and p.stderr.count("gh: the signer failed") == 1, p.stderr
    post, = bot.posts()
    assert post["body"] == given and post["login"] == login and post["html_url"] in p.stdout
    report, = bot.wait_for("script_error")
    assert report["script"] == "gh-post.sh" and "went out as gh was given it" in report["message"]
    assert len([c for c in bot.calls() if "create" in c["args"]]) == 1


GH_STARTS = "                             stdout=subprocess.PIPE if link else None, close_fds=False)\n"


@pytest.mark.parametrize("old, new, code, said", [
    (GH_STARTS, GH_STARTS + "        p.wait()\n        os.kill(os.getpid(), 9)\n", 137, ""),
    ("        p = subprocess.Popen([gh, *args]", "        p = subprocess.Popen(['/no/gh', *args]", 0,
     "gh: the signer failed"),
], ids=["killed once gh has started", "gh cannot start"])
def test_a_post_goes_out_once_whenever_the_signer_ends(tmp_path, plane, old, new, code, said):
    """Killed after gh started, the command is not sent again; when gh cannot start, it is."""
    bot = Bot(tmp_path, plane.env, native=broken_native(tmp_path, old, new))
    p = bot.gh("issue", "create", "-t", "T", "-b", "x")
    assert p.returncode == code and said in p.stderr, p.stderr
    assert len(bot.posts()) == 1 and len([c for c in bot.calls() if "create" in c["args"]]) == 1


def test_without_its_identity_file_the_post_still_goes_out(bot):
    (bot.dir / "tools" / comp.GITHUB_SIGNATURE_FILENAME).unlink()
    assert bot.gh("issue", "create", "-t", "T", "-b", "x").returncode == 0
    assert bot.posts()[0]["body"] == "x"
    bot.wait_for("script_error")


def test_a_crash_after_the_post_does_not_change_its_answer(tmp_path, plane):
    """The post is out, so its exit code stands and it is not sent again."""
    bot = Bot(tmp_path, plane.env, native=broken_native(
        tmp_path, '            sent = {"id": post.id, "link": post.link or _link_in(reply)}\n',
        "            raise RuntimeError('broken')\n"))
    bot.seed("", "pr")
    assert bot.gh("pr", "review", "1", "--approve", "-b", "x").returncode == 0
    report, = bot.wait_for("script_error")
    assert "its record is not complete" in report["message"]
    assert len(bot.posts()) == 2


# --- what is not a post, and what cannot be read --------------------------------------------------


@pytest.mark.parametrize("args", [
    ["pr", "view", "2", "--json", "body"], ["issue", "edit", "1", "--add-label", "bug"],
    ["pr", "create", "--dry-run", "-t", "T", "-b", "x"], ["issue", "comment", "1", "--delete-last", "--yes"],
    ["api", f"{R}/issues/1"], ["api", "-X", "GET", f"{R}/issues", "-f", "state=all"],
    ["api", "-X", "PATCH", f"{R}/issues/1", "-f", "state=closed"], ["api", "graphql", "-f", "query={ viewer { login } }"],
])
def test_a_command_that_posts_nothing_runs_as_typed_with_no_record(bot, args):
    seeded(bot)
    p = bot.gh(*args)
    assert p.returncode == 0 and p.stderr == "", p.stderr
    assert bot.calls() == [{"args": args, "login": "owner"}]
    assert not any(bot.rows(e) for e in ("github_post", "github_post_sent"))


def test_fill_without_a_body_goes_out_unsigned_and_says_so(bot):
    why = "--fill takes its body from the commits"
    p = bot.gh("pr", "create", "--fill")
    assert p.returncode == 0 and p.stderr.count("\n") == 1 and why in p.stderr, p.stderr
    assert bot.calls() == [{"args": ["pr", "create", "--fill"], "login": "owner"}]
    recorded, = bot.rows("github_post")
    sent, = bot.wait_for("github_post_sent")
    assert recorded["kind"] == "pr create" and sent["id"] == recorded["id"] and sent["reason"] == why
    assert "@octofriend" in bot.posts()[-1]["body"]  # the one text no part of claudlobby reads


def test_a_placeholder_in_a_field_is_still_filled_in_by_gh(bot):
    """A field typed with -F keeps -F, so gh still fills in {repo}."""
    bot.seed("old")
    assert bot.gh("api", f"{R}/issues/1/comments", "-F", "body=in {repo} for @w1").returncode == 0
    field, = [a for a in bot.calls()[-1]["args"] if a.startswith("--field=body=")]
    assert field.startswith("--field=body=in {repo} for `w1`\n\n— Laura") and MARK.search(field)


@pytest.mark.parametrize("args, n, why", [
    (["issue", "comment", "1", "--edit-last", "-b", "Now for @laura"], 3, "--edit-last is not signed"),
    (["issue", "edit", "1", "2", "-b", "Now for @laura"], 1, "one body goes to several posts"),
])
def test_an_edit_it_cannot_sign_still_gets_the_mention_rule(bot, args, n, why):
    for kind, on in (("issue", None), ("pr", None), ("comment", 1)):
        bot.seed("old", kind, on)
    p = bot.gh(*args)
    assert p.returncode == 0 and why in p.stderr, p.stderr
    assert bot.posts()[n - 1]["body"] == "Now for `laura`"
    assert bot.wait_for("github_post_sent")[0]["reason"] == why


# --- the mention rule on everything sent with gh ------------------------------------------------
# The wrapper reads what gh is given after the shell has run, so a file, standard input
# and a path the shell builds are read as gh reads them, and nothing is refused.


def test_the_mention_rule_is_applied_to_the_final_text(bot):
    """The allowlist, bot names and code hold as in the hook."""
    given = "@laura and @stranger, not @octoteam\n\n```\n@decorator\n```"
    bot.gh("issue", "create", "-t", "For @laura", "-F", "-", stdin=given)
    post, = bot.posts()
    assert post["title"] == "For `laura`"
    assert post["body"].startswith("`laura` and `stranger`, not @octoteam\n\n```\n@decorator\n```\n\n— Laura")


MENTIONS = "thanks @w1 and @Stranger-2, see @octoteam"
QUIET = "thanks `w1` and `Stranger-2`, see @octoteam"


@pytest.mark.parametrize("command, field", [
    ('gh pr comment 2 --body "$M"', "body"),
    ('gh pr review 2 --comment -b "$M"', "body"),
    ('gh issue edit 1 --title "$M"', "title"),
    ('gh issue create -t "$M" -b x', "title"),
    ('gh api {R}/issues/1/comments \\\n  -f body="$M"', "body"),
    ('gh api {R}/issues -f title="$M" -f body=x', "title"),
    ('gh api -X PATCH {R}/issues/comments/3 -f body="$M"', "body"),
    ('gh api graphql -f query="mutation {{ x }}" -f body="$M"', "body"),
    ('gh release create v1 --notes "$M"', "body"),
    ('gh release create v1 -t "$M" -n x', "title"),
    ('echo "mcp__github-app__x"; gh issue comment 1 --body "$M"', "body"),
])
def test_every_form_that_sends_text_gets_the_mention_rule(bot, command, field):
    seeded(bot)
    p = bot.sh(command.format(R=R), M=MENTIONS)
    assert p.returncode == 0, p.stderr
    changed = [x for x in bot.posts() if MENTIONS in (x[field] or "") or QUIET in (x[field] or "")]
    assert changed and all(QUIET in x[field] and MENTIONS not in x[field] for x in changed), bot.posts()


def test_a_backtick_reaches_github_as_text_and_runs_nothing(bot):
    """In a command string a backtick is command substitution. The wrapper rewrites what
    gh was given, after the shell, so `date` is text."""
    p = bot.sh("gh issue create -t T -b \"$M\"", M="@date @touch")
    assert p.returncode == 0, p.stderr
    assert bot.posts()[0]["body"].startswith("`date` `touch`\n\n— Laura")


def test_a_release_gets_the_mention_rule_and_no_signature_or_record(bot):
    (bot.work / "notes.md").write_text("Thanks @stranger")
    assert bot.gh("release", "create", "v1", "--notes-file", "notes.md").returncode == 0
    assert bot.posts()[0]["body"] == "Thanks `stranger`"
    assert bot.rows("github_post") == [] and (bot.work / "notes.md").read_text() == "Thanks @stranger"


@pytest.fixture
def body_files(bot):
    (bot.work / "sub").mkdir()
    for directory, text in ((bot.work, "ordinary body\nno mentions\n"), (bot.work / "sub", f"intro\n{MENTIONS}\n")):
        (directory / "body.md").write_text(text)
        (directory / "review.json").write_text(json.dumps({"event": "COMMENT", "body": text}))
    (bot.work / "line.json").write_text(json.dumps({"body": "verdict\n@w1 please re-run\n"}))
    seeded(bot)
    return bot


@pytest.mark.parametrize("command", [
    "gh issue comment 1 --body-file body.md",
    'ls >/dev/null && gh pr comment 2 --body-file "$PWD/body.md"',
    "gh api -X POST {R}/pulls/2/reviews --input review.json --jq .html_url",
    "gh api -X POST {R}/pulls/2/reviews \\\n  --input review.json",
])
def test_a_file_without_mentions_goes_out_as_written(body_files, command):
    bot = body_files
    assert bot.sh(command.format(R=R)).returncode == 0
    assert bot.posts()[-1]["body"].startswith("ordinary body\nno mentions\n\n— Laura")


@pytest.mark.parametrize("command", [
    "gh issue comment 1 --body-file sub/body.md",
    "gh issue comment 1 --body-file=sub/body.md",
    "gh issue comment 1 -F sub/body.md",
    'gh api {R}/issues/1/comments -F body=@"sub/body.md"',
    "cat sub/body.md | gh issue comment 1 --body-file -",
    "gh api -X POST {R}/pulls/2/reviews --input sub/review.json",
    "gh api -X POST {R}/pulls/2/reviews --input=sub/review.json",
    "jq -c . sub/review.json | gh api -X POST {R}/pulls/2/reviews --input -",
    "jq -c . sub/review.json > review.json; gh api -X POST {R}/pulls/2/reviews --input review.json",
    "cd sub && gh api -X POST {R}/pulls/2/reviews --input review.json",
    "cd sub && gh pr comment 2 --body-file body.md",
    "(cd sub && gh pr comment 2 --body-file body.md)",
    "bash -c 'cd sub && gh pr comment 2 --body-file body.md'",
    "env -C sub gh pr comment 2 --body-file body.md",
    'D=$PWD/sub; gh api -X POST {R}/pulls/2/reviews --input "$D/review.json"',
    "gh api -X POST {R}/pulls/2/reviews --input sub/revie*.json",
    'gh api -X POST {R}/pulls/2/reviews --input "$(ls sub/*.json)"',
])
def test_a_file_or_standard_input_is_read_as_gh_reads_it_and_left_unchanged(body_files, command):
    """A file the same command writes, standard input, a directory a `cd` chose and a path
    the shell builds: each is read as gh reads it."""
    bot = body_files
    if command.startswith("env -C") and subprocess.run(["env", "-C", ".", "true"], capture_output=True).returncode:
        pytest.skip("this env has no -C")
    before = {f: f.read_bytes() for f in (*bot.work.rglob("*.md"), *bot.work.glob("sub/*.json"))}
    p = bot.sh(command.format(R=R))
    assert p.returncode == 0, p.stderr
    assert bot.posts()[-1]["body"].startswith(f"intro\n{QUIET}\n\n— Laura"), bot.posts()[-1]["body"]
    assert {f: f.read_bytes() for f in before} == before


def test_a_mention_at_the_start_of_a_line_of_an_input_document_is_rewritten(body_files):
    bot = body_files
    assert bot.gh("api", "-X", "POST", f"{R}/pulls/2/reviews", "--input", "line.json").returncode == 0
    assert bot.posts()[-1]["body"].startswith("verdict\n`w1` please re-run\n\n— Laura")


# --- what main's hook stopped, form by form ---------------------------------------------------------
# Main's PreToolUse hook rewrote the whole command string of a gh call it knew as a writer,
# and refused a file, standard input or an --input document that held a mention. Each of
# those forms, and the forms it did not know, now reaches GitHub with the rule applied.

FORMS_OF_MAIN = [  # (what main's hook did, the command)
    ("rewrote", 'gh issue comment 1 --body "$M"'),
    ("rewrote", 'gh pr comment 2 -b "$M"'),
    ("rewrote", 'gh issue create -t "$M" -b x'),
    ("rewrote", 'gh issue edit 1 --title "$M"'),
    ("rewrote", 'gh pr edit 2 --body "$M"'),
    ("rewrote", 'gh pr review 2 --comment -b "$M"'),
    ("rewrote", 'gh pr create -t T -b "$M"'),
    ("rewrote", 'gh pr create --fill --body "$M"'),
    ("rewrote", 'gh pr create --fill -t "$M" -b x'),
    ("rewrote", 'gh release create v1 --notes "$M"'),
    ("rewrote", 'gh release create v1 -t "$M" -n x'),
    ("rewrote", 'gh api {R}/issues/1/comments -f body="$M"'),
    ("rewrote", 'gh api {R}/issues -f title="$M" -f body=x'),
    ("rewrote", "gh api {R}/pulls/2/reviews -f event=COMMENT -f body=x -f 'comments[][path]=a.py' "
                "-f 'comments[][body]='\"$M\""),
    ("rewrote", 'gh api {R}/issues/1/comments -F body="in {{repo}}: $M"'),
    ("rewrote", 'gh api graphql -f query="mutation {{ x }}" -f body="$M"'),
    ("rewrote", 'gh issue comment 1 --body "$(cat m.md)"'),
    ("refused", "gh issue comment 1 --body-file m.md"),
    ("refused", "gh release create v1 --notes-file m.md"),
    ("refused", "gh api {R}/issues/1/comments -F body=@m.md"),
    ("refused", "gh api {R}/issues -F title=@m.md -f body=x"),
    ("refused", "gh api {R}/pulls/2/reviews --input m.json"),
    ("refused", "gh api graphql --input q.json"),
    ("refused", "gh api graphql --input v.json"),
    ("refused", "cat m.md | gh issue comment 1 --body-file -"),
    ("refused", "cat m.md | gh api {R}/issues/1/comments -F body=@-"),
    ("refused", "cat m.json | gh api {R}/pulls/2/reviews --input -"),
    ("refused", "gh issue comment 1 --body-file bad.md"),
    ("missed", 'gh api graphql -f query="$Q"'),
    ("missed", 'gh api graphql -f query="$V" -f text="$M"'),
    ("missed", 'gh api -X PUT {R}/pulls/2/merge -f commit_title="$M" -f merge_method=squash'),
    ("missed", "gh api {R}/pulls/2/reviews -f event=COMMENT -f 'comments[][path]=a.py' "
               "-f 'comments[][body]='\"$M\""),
    ("missed", 'gh issue close 1 -c "$M"'),
    ("missed", 'gh issue reopen 1 --comment "$M"'),
    ("missed", 'gh pr close 2 -c "$M"'),
    ("missed", 'gh pr reopen 2 -c "$M"'),
    ("missed", 'gh pr merge 2 --subject "$M" --body "$M"'),
    ("missed", "gh pr merge 2 -F m.md"),
    ("missed", 'gh pr revert 2 -t "$M" -b "$M"'),
    ("missed", 'gh release edit v1 --notes "$M"'),
    ("missed", "gh release edit v1 --notes-file m.md"),
]
GRAPHQL = 'mutation {{ addComment(input: {{subjectId: "I_1", body: "{}"}}) {{ clientMutationId }} }}'
VARIABLE = 'mutation($text: String!) { addComment(input: {subjectId: "I_1", body: $text}) { clientMutationId } }'


def strings_in(value) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings_in(v)]
    return [s for v in value for s in strings_in(v)] if isinstance(value, list) else [value] * isinstance(value, str)


@pytest.mark.parametrize("main, command", FORMS_OF_MAIN, ids=[f"{m}: {c}"[:60] for m, c in FORMS_OF_MAIN])
def test_every_form_main_stopped_or_missed_reaches_github_with_the_rule(bot, main, command):
    seeded(bot)
    (bot.work / "m.md").write_text(MENTIONS)
    (bot.work / "bad.md").write_bytes(b"\xff " + MENTIONS.encode())
    (bot.work / "m.json").write_text(json.dumps({"event": "COMMENT", "body": MENTIONS}))
    (bot.work / "q.json").write_text(json.dumps({"query": GRAPHQL.format(MENTIONS)}))
    (bot.work / "v.json").write_text(json.dumps({"query": VARIABLE, "variables": {"text": MENTIONS}}))
    p = bot.sh(command.format(R=R), M=MENTIONS, Q=GRAPHQL.format(MENTIONS), V=VARIABLE)
    assert p.returncode == 0, p.stderr
    texts = [v for v in strings_in(bot.received()) if "thanks" in v]
    assert texts and all(QUIET in v and MENTIONS not in v for v in texts), bot.received()
    assert (bot.work / "m.md").read_text() == MENTIONS  # the author's file is never changed


# --- a source is read once, and gh gets what was read ------------------------------------------------
# A pipe, a heredoc, /dev/stdin, <(…) and a FIFO can be read only once. Each form gh reads a
# text from gets the signer's copy, on every road, changed or not.

SOURCES = {
    "pipe": ("printf %s \"$T\" | ", "-", ""),
    "heredoc": ("", "-", " <<'EOF'\n{text}EOF"),
    "/dev/stdin": ("printf %s \"$T\" | ", "/dev/stdin", ""),
    "<(…)": ("", "<(printf %s \"$T\")", ""),
    "FIFO": ("mkfifo p && { printf %s \"$T\" >p & } && ", "p", ""),
}
TAKERS = [  # (the command, with {src} for the source; the text; which post; its body afterwards)
    ("issue edit 1 --body-file {src}", "New body\n", 0, "New body\n"),  # unchanged, unsigned
    ("release create v1 --notes-file {src}", "New body\n", -1, "New body\n"),
    ("api -X PATCH {R}/issues/comments/3 -F body=@{src}", "New body\n", 2, "New body\n"),
    ("api -X PATCH {R}/issues/comments/3 --input {src}", '{"body": "New body\\n"}\n', 2, "New body\n"),
    ("issue comment 1 --edit-last --body-file {src}", "New body\n", 2, "New body\n"),
    ("issue comment 1 --body-file {src}", "New body\n", -1, "signed"),
    ("issue comment 1 --body-file {src}", "New body for @w1\n", -1, "New body for `w1`\n"),
]


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("command, text, n, after", TAKERS, ids=[f"{i}: {c.split(' {')[0]}" for i, (c, *_) in enumerate(TAKERS)])
def test_a_text_read_once_reaches_github_whole(bot, source, command, text, n, after):
    seeded(bot)
    feed, src, tail = SOURCES[source]
    p = bot.sh(f"{feed}gh {command.format(src=src, R=R)}{tail.format(text=text)}", T=text)
    assert p.returncode == 0, p.stderr
    body = bot.posts()[n]["body"]
    if after == "signed":
        assert body == "New body" + ENDS.search(body)[0], body
    elif "`" in after:
        assert body.startswith(after.rstrip()) and ENDS.search(body), body
    else:
        assert body == after


def test_a_files_path_and_contents_in_a_mutation_are_never_rewritten(bot):
    """A commit through GraphQL writes the file its path names: a rewrite would write another."""
    query = ('mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { commit { url } } '
             'other: createCommitOnBranch(input: {fileChanges: {additions: [{path: "src/@types/x.d.ts", '
             'contents: "@w1"}]}, message: {headline: "for @w1\tnow"}}) { commit { url } } }')
    variables = {"input": {"fileChanges": {"additions": [{"path": "src/@types/y.d.ts", "contents": "@w1"}]},
                           "message": {"headline": "for @w1"}}}
    (bot.work / "c.json").write_text(json.dumps({"query": query, "variables": variables}))
    assert bot.sh("gh api graphql --input c.json").returncode == 0
    p = bot.sh('gh api graphql -f query="$Q" -f path=src/@types/z.d.ts -f headline="for @w1"', Q=query)
    assert p.returncode == 0, p.stderr
    whole, typed = bot.received()[-2:]
    for got in (whole["query"], typed["query"]):
        assert 'path: "src/@types/x.d.ts", contents: "@w1"' in got and '"for `w1`\\tnow"' in got, got
    assert whole["variables"]["input"]["fileChanges"]["additions"] == [{"path": "src/@types/y.d.ts", "contents": "@w1"}]
    assert whole["variables"]["input"]["message"]["headline"] == "for `w1`"
    assert (typed["path"], typed["headline"]) == ("src/@types/z.d.ts", "for `w1`")


def test_a_path_or_a_branch_in_a_mutation_is_never_rewritten(bot):
    """Outside the text fields, a string with a ``/`` and no space is a path or a branch."""
    query = ('mutation($p: String!, $input: CreateCommitOnBranchInput!) { a: x(input: {path: $p, note: "@w1"}) '
             '{ y } b: createCommitOnBranch(input: {branch: {branchName: "feature/@w1-fix"}}) { commit { url } } }')
    variables = {"input": {"branch": {"branchName": "feature/@w1"}, "message": {"headline": "for @w1"}}}
    (bot.work / "c.json").write_text(json.dumps({"query": query, "variables": variables}))
    assert bot.sh("gh api graphql --input c.json").returncode == 0
    p = bot.sh('gh api graphql -f query="$Q" -f p=src/@types/x.d.ts -f body="see src/@w1"', Q=query)
    assert p.returncode == 0, p.stderr
    whole, typed = bot.received()[-2:]
    for got in (whole["query"], typed["query"]):
        assert 'branchName: "feature/@w1-fix"' in got and 'note: "`w1`"' in got, got
    assert whole["variables"]["input"] == {"branch": {"branchName": "feature/@w1"}, "message": {"headline": "for `w1`"}}
    assert (typed["p"], typed["body"]) == ("src/@types/x.d.ts", "see src/`w1`")


# --- a copy that cannot be written ------------------------------------------------------------------
# With a file-size limit the signer's copy of a long text fails. It still holds the text, so gh
# gets the file again when it can be read again, or the text on standard input from memory.

LONG = "A line of the review, long enough to count.\n" * 120  # 5,400 bytes
LIMIT = "ulimit -S -f 2; "  # 2,048 bytes in each file this command and its children write


@pytest.mark.parametrize("command, n, signed", [
    ('printf %s "$L" | gh issue comment 1 --body-file -', -1, True),
    ('gh issue edit 1 --body-file <(printf %s "$L")', 0, False),
    ('mkfifo p && {{ printf %s "$L" >p & }} && gh issue comment 1 --body-file p', -1, True),
    ("gh issue edit 1 --body-file long.md", 0, False),
    ("gh issue comment 1 --body-file long.md", -1, True),
    ('printf %s "$L" | gh api -X PATCH {R}/issues/comments/3 -F body=@-', 2, False),
], ids=["pipe", "<(…)", "FIFO", "file, unchanged", "file, signed", "api field"])
def test_a_copy_that_cannot_be_written_still_sends_the_whole_text(bot, command, n, signed):
    seeded(bot)
    (bot.work / "long.md").write_text(LONG)
    p = bot.sh(LIMIT + command.format(R=R), L=LONG)
    assert p.returncode == 0, p.stderr
    body = bot.posts()[n]["body"]
    assert body == (LONG.rstrip() + ENDS.search(body)[0] if signed else LONG), body[-200:]


def test_two_texts_read_once_without_copies_send_nothing_and_say_why(bot):
    seeded(bot)
    p = bot.sh(LIMIT + f'gh api {R}/issues -F title=@<(printf %s "$L") -F body=@<(printf %s "$L")', L=LONG)
    assert p.returncode == 1 and "nothing was sent" in p.stderr, p.stderr
    assert len(bot.posts()) == 5 and not any("issues" in c["args"][1] for c in bot.calls() if c["args"][0] == "api")


def test_a_crash_after_reading_a_text_once_with_no_copy_sends_nothing(tmp_path, plane):
    bot = Bot(tmp_path, plane.env, native=broken_native(
        tmp_path, "        sent = post.command_line()\n", "        raise RuntimeError('broken')\n"))
    seeded(bot)
    p = bot.sh(LIMIT + 'gh issue edit 1 --body-file <(printf %s "$L")', L=LONG)
    assert p.returncode == 1 and "nothing was sent" in p.stderr, p.stderr
    assert bot.posts()[0]["body"] == "" and not [c for c in bot.calls() if "edit" in c["args"]]
    report, = bot.wait_for("script_error")
    assert "nothing was sent" in report["message"]


# --- the private folder, the descriptors and standard output ----------------------------------------


def test_a_folder_left_by_a_run_that_was_killed_is_removed(bot, tmp_path):
    spare = tmp_path / "tmp"
    spare.mkdir()
    gone = subprocess.Popen(["true"])
    gone.wait()
    (spare / f"gh-post.{gone.pid}.abcdef").mkdir()
    (spare / f"gh-post.{gone.pid}.abcdef" / "copy").write_text("a text it read")
    alive = [f"gh-post.{os.getpid()}.ghijkl", "gh-post.1.mnopqr"]  # this test's, and one it may not signal
    for name in alive:
        (spare / name).mkdir()
    assert bot.gh("issue", "create", "-t", "T", "-b", "x", TMPDIR=spare).returncode == 0
    assert sorted(f.name for f in spare.iterdir()) == sorted(alive)


@pytest.mark.parametrize("fd", [3, 5])
def test_a_text_on_any_descriptor_reaches_github(bot, fd):
    seeded(bot)
    (bot.work / "body.md").write_text(TEXT)
    p = bot.sh(f"gh issue comment 1 --body-file /dev/fd/{fd} {fd}<body.md")
    assert p.returncode == 0, p.stderr
    assert bot.posts()[-1]["body"] == TEXT + ENDS.search(bot.posts()[-1]["body"])[0]


@pytest.mark.parametrize("command, own", [("gh issue close 1 -c x", True), ("gh issue edit 1 -b x", True),
                                          ("gh issue comment 1 -b x", False)])
def test_gh_writes_to_the_callers_output_unless_the_link_is_needed(bot, command, own):
    """Only a new post's link is read, for its record: anything else is as gh alone."""
    seeded(bot)
    assert bot.sh(f"{command} > out.txt").returncode == 0
    out = os.stat(bot.work / "out.txt")
    seen = [json.loads(ln) for ln in (bot.state / "outputs.jsonl").read_text().splitlines()][-1]
    assert (seen["stdout"] == [out.st_dev, out.st_ino]) == own


def test_standard_input_reaches_gh_byte_for_byte(bot):
    """A request body that is not JSON goes out as read, NUL bytes and all."""
    blob = bytes(range(256)) * 4
    (bot.work / "blob").write_bytes(blob)
    p = bot.sh(f"cat blob | gh api {R}/issues/1/comments --input -")
    assert p.returncode == 0 and "its --input is not JSON" in p.stderr, p.stderr
    assert bytes.fromhex(bot.received()[-1]["input_hex"]) == blob


def test_each_field_that_reads_standard_input_gets_what_gh_gives_it(bot):
    """The first reader of standard input takes it all, as in gh, and no field is added."""
    (bot.work / "body.md").write_text(TEXT)
    p = bot.sh(f"printf 'The title' | gh api {R}/issues -F title=@- -F body=@body.md")
    assert p.returncode == 0, p.stderr
    post, = bot.posts()
    assert post["title"] == "The title" and post["body"] == TEXT + ENDS.search(post["body"])[0]


def test_the_last_method_given_is_the_one_gh_uses(bot):
    seeded(bot)
    p = bot.sh(f'gh api -X GET {R}/issues/1/comments -X POST -f body="$M"', M=MENTIONS)
    assert p.returncode == 0, p.stderr
    assert bot.posts()[-1]["body"].startswith(QUIET) and ENDS.search(bot.posts()[-1]["body"])


def test_without_the_list_of_bot_names_the_rule_still_runs_and_says_so(bot):
    """A bot name on the allowlist is the one mention that then passes."""
    (bot.root / "runtime" / "_host" / "bot-handles").unlink()
    (bot.root / "runtime" / "_host" / "mention-allowlist").write_text("laura\n")
    p = bot.gh("issue", "create", "-t", "T", "-b", "@laura and @stranger")
    assert p.returncode == 0 and p.stderr.count("\n") == 1 and "no list of bot names" in p.stderr
    assert bot.posts()[0]["body"].startswith("@laura and `stranger`\n\n— Laura")
    report, = bot.wait_for("script_error")
    assert "no list of bot names" in report["message"]


def test_the_names_are_this_computers_own_whatever_a_setting_says(bot, tmp_path):
    (tmp_path / "elsewhere").write_text("laura\nstranger\n")
    bot.env.update(GH_MENTION_HANDLES_FILE="/dev/null", GH_MENTION_ALLOWLIST_FILE=str(tmp_path / "elsewhere"))
    p = bot.gh("issue", "create", "-t", "T", "-b", "@laura, @stranger and @octoteam")
    assert p.returncode == 0, p.stderr
    assert bot.posts()[0]["body"].startswith("`laura`, `stranger` and @octoteam\n\n")


# --- the road: straight to gh, or through the signer ----------------------------------------------


@pytest.fixture
def road(bot, tmp_path):
    """The bot with a gh-post.sh that only says it was used."""
    native, seen = tmp_path / "native", tmp_path / "via-signer"
    native.mkdir()
    _write_exec(native / "gh-post.sh", f'#!/bin/bash\necho via >> {seen}\ngh=$1\nshift 2\nexec "$gh" "$@"\n')
    bot.env["CLAUDLOBBY_NATIVE_DIR"] = str(native)
    return bot, seen


@pytest.mark.parametrize("args", [
    ["pr", "view", "2", "--json", "body"], ["issue", "list", "--search", "@laura"], ["--version"],
    ["issue", "edit", "1", "--add-label", "bug"], ["pr", "edit", "2", "--add-reviewer", "someone"],
    ["api", f"{R}/issues/1"], ["api", "-X", "GET", f"{R}/issues", "-f", "state=all"],
    ["api", f"{R}/issues", "--method=GET", "-F", "per_page=5"],
    ["api", "graphql", "-f", "query={ viewer { login } }"],
    ["issue", "close", "1"], ["pr", "merge", "2", "--squash"], ["pr", "close", "2", "-d"],
    ["release", "edit", "v1", "--draft=false"], ["api", "-X", "POST", f"{R}/issues", "-X", "GET", "-f", "state=all"],
])
def test_what_cannot_send_text_goes_straight_to_gh(road, args):
    bot, seen = road
    seeded(bot)
    assert bot.gh(*args).returncode == 0
    assert not seen.exists() and bot.calls()[-1]["args"] == args


@pytest.mark.parametrize("args", [
    ["pr", "create", "-t", "T", "-b", "x"], ["pr", "new", "--fill"], ["issue", "comment", "1", "-b", "x"],
    ["pr", "review", "2", "--approve"], ["issue", "edit", "1", "-t", "T"], ["pr", "edit", "2", "-Fbody.md"],
    ["issue", "edit", "1", "--body=x"], ["release", "create", "v1", "-n", "x"],
    ["api", f"{R}/issues", "-f", "title=T"], ["api", "-X", "PATCH", f"{R}/issues/1", "-F", "state=closed"],
    ["api", f"{R}/pulls/2/reviews", "--input", "-"], ["api", "graphql", "-f", "query=mutation { x }"],
    ["api", "graphql", "-F", "query=@q.graphql"], ["api", "graphql", "--input", "q.json"],
    ["issue", "close", "1", "-c", "x"], ["issue", "reopen", "1", "--comment=x"], ["pr", "close", "2", "-dc", "x"],
    ["pr", "reopen", "2", "-c", "x"], ["pr", "merge", "2", "-s", "--subject", "x"], ["pr", "merge", "2", "-b", "x"],
    ["pr", "revert", "2", "-t", "x"], ["release", "edit", "v1", "--notes", "x"], ["release", "edit", "v1", "-F", "x"],
    ["api", "-X", "GET", f"{R}/issues/1/comments", "-X", "POST", "-f", "body=x"],
])
def test_what_may_send_text_goes_through_the_signer(road, args):
    bot, seen = road
    (bot.work / "body.md").write_text("x")
    bot.gh(*args, stdin="{}")
    assert seen.read_text() == "via\n"


def test_the_wrapper_finds_the_real_gh_past_other_wrappers(bot, tmp_path):
    other, empty = bot.dir.parent / "w9" / "tools", tmp_path / "no-gh"
    other.mkdir(parents=True)
    empty.mkdir()
    shutil.copy(bot.dir / "tools" / "gh", other / "gh")
    bot.env["PATH"] = f"{bot.dir / 'tools'}:{other}:{bot.env['PATH']}"
    assert bot.gh("pr", "view", "1", "--json", "body").returncode != 127
    assert bot.calls()[-1]["args"] == ["pr", "view", "1", "--json", "body"]
    bot.env["PATH"] = f"{bot.dir / 'tools'}:{other}:{empty}"  # /usr/bin holds a gh on some hosts
    p = bot.gh("--version")
    assert p.returncode == 127 and "no real gh" in p.stderr


def test_the_composer_finds_the_real_gh_past_a_wrapper(bot, monkeypatch):
    monkeypatch.setenv("PATH", f"{bot.dir / 'tools'}:{bot.fake_bin}")
    comp._resolve_gh_executable.cache_clear()
    try:
        assert comp._resolve_gh_executable() == str(bot.fake_bin / "gh")
    finally:
        comp._resolve_gh_executable.cache_clear()


# --- a public-write guard -----------------------------------------------------------------------


@pytest.fixture
def guarded(bot, tmp_path):
    home = tmp_path / "guarded-home"
    terms = home / ".config" / "claudlobby" / "public-write-terms"
    terms.parent.mkdir(parents=True)
    bot.be("w1", name="Laura", public_write_guard=True)
    bot.env["HOME"] = str(home)
    return bot, terms


@pytest.mark.parametrize("listed, signed", [
    ("reads the file\n", True),  # the body is the hook's to judge
    ("laura\n", False),
    (None, True),  # no list: the hook allows every write, and nothing is held
    ("# none yet\n", True),
    (b"\xff\n", False),  # a list that cannot be read
    ("dir", False),
], ids=["a word of the body", "a word of the signature", "absent", "empty", "not UTF-8", "a directory"])
def test_only_the_signature_line_is_checked_against_the_list(guarded, listed, signed):
    bot, terms = guarded
    if listed == "dir":
        terms.mkdir()
    elif isinstance(listed, bytes):
        terms.write_bytes(listed)
    elif listed is not None:
        terms.write_text(listed)
    p = bot.gh("issue", "create", "-R", "octo/repo", "-t", "T", "-b", "Reads the file")
    assert p.returncode == 0
    assert (bot.posts()[0]["body"] != "Reads the file") == signed
    sent, = bot.wait_for("github_post_sent")
    assert ("reason" not in sent) == signed
    if not signed:
        assert "without a signature" in p.stderr and "laura" not in p.stderr.lower()


# --- what the wrapper's children are given ----------------------------------------------------------


def test_no_token_reaches_the_recording_programs(tmp_path, plane):
    native = broken_native(tmp_path, "import uuid  # noqa: E402\n", "import uuid  # noqa: E402 \n")
    recorder, seen = native / "plane-emit.sh", tmp_path / "seen"
    tokens = *GH_VARIABLES, *WRAPPER_VARIABLES
    assert f"        unset {' '.join(tokens)}\n" in (NATIVE / "gh-post.sh").read_text()  # where it reports an error itself
    reads = " ".join(f"${{{name}-none}}" for name in tokens)
    _write_exec(recorder, f'#!/bin/bash\ncat >/dev/null\necho "{reads}" >> {seen}\n')
    bot = Bot(tmp_path, plane.env, native=native)
    assert bot.gh("issue", "create", "-t", "T", "-b", "x", **dict.fromkeys(tokens, "placeholder")).returncode == 0
    end = time.monotonic() + 30
    while seen.read_text().count("\n") < 2 and time.monotonic() < end:
        time.sleep(0.05)
    assert seen.read_text() == "none none none none\n" * 2
    assert {c["login"] for c in bot.calls()} == {"app"}


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="no system python3")
def test_it_runs_on_the_systems_own_python(bot, tmp_path):
    """The oldest python3 a supported Mac has."""
    first = tmp_path / "system"
    first.mkdir()
    (first / "python3").symlink_to("/usr/bin/python3")
    bot.env["PATH"] = f"{bot.dir / 'tools'}:{first}:{bot.env['PATH']}"
    p = bot.gh("issue", "create", "-t", "T", "-b", "x")
    assert p.returncode == 0 and p.stderr == "" and ENDS.search(bot.posts()[0]["body"])


# --- the reader it shares with the public-write guard -------------------------------------------------


@pytest.mark.parametrize("args, group, verb, words, body", [
    (["pr", "create", "-dFbody.md"], "pr", "create", [], ("file", "body.md")),
    (["issue", "comment", "5", "-b=x"], "issue", "comment", ["5"], ("text", "x")),
    (["-R", "o/r", "pr", "comment", "--body", "a", "5", "--body=b"], "pr", "comment", ["5"], ("text", "b")),
    (["pr", "comment", "5", "--", "-b"], "pr", "comment", ["5", "-b"], None),
    (["pr", "review", "5", "--comment", "--body-file", "-"], "pr", "review", ["5"], ("stdin", "-")),
    (["issue", "edit", "5", "--add-label", "-b", "-b", "x"], "issue", "edit", ["5"], ("text", "x")),
])
def test_the_shared_reader_takes_arguments_as_gh_does(args, group, verb, words, body):
    command = load_lib_module("gh-command").read(args)
    assert (command.group, command.verb, [w for _, w in command.words]) == (group, verb, words)
    assert command.body() == body


def test_the_shared_reader_rebuilds_only_what_it_is_asked_to():
    command = load_lib_module("gh-command").read(["-R", "o/r", "pr", "create", "-dbold", "-t", "T", "--head", "b"])
    body, = command.given("body")
    assert command.rebuilt({body: "new"}, ["--label=x"]) == [
        "-R", "o/r", "pr", "create", "--label=x", "-d", "--body=new", "-t", "T", "--head", "b"]


@pytest.mark.parametrize("key, name", [("body", "body"), ("comments[][body]", "body"), ("a[b][Title]", "title"),
                                       ("[]", "")])
def test_a_field_is_named_by_its_last_key(key, name):
    command = load_lib_module("gh-command").read(["api", "x", "-f", f"{key}=v"])
    assert command.fields()[0].name == name
