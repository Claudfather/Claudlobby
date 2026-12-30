#!/usr/bin/env python3
"""A stand-in for `gh` and for GitHub, for the signed-posts tests (#3405).

It reads a command the way gh does (its own argparse tables, never the reader under
test), keeps every post and release it receives in $FAKE_GITHUB/posts.json, and
answers as gh would: the post's link for a posting verb, nothing for `pr review`, the
post's JSON for `gh api`. Every call goes to $FAKE_GITHUB/calls.jsonl with its arguments and the
login it ran with, and every text it read, from the command, a file or standard input,
to $FAKE_GITHUB/received.jsonl, and what its standard output is (device and inode) to
$FAKE_GITHUB/outputs.jsonl. A file-size limit set for the wrapper is lifted here: the
stand-in GitHub keeps what it is sent. It never opens a network connection.

  - a blank comment and a body over 65,536 characters are refused, as GitHub does;
  - $FAKE_GH_LOSE_REPLY: the post is stored, and the caller sees a failed call;
  - $FAKE_GH_OFFLINE: every call fails before anything is stored;
  - $FAKE_GH_VISIBILITY: what a repository's visibility read answers (public).

The login is "app" when a GH_TOKEN is set and "owner" when none is.
"""

import argparse
import atexit
import json
import os
import re
import resource
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_GITHUB"])
resource.setrlimit(resource.RLIMIT_FSIZE, (resource.getrlimit(resource.RLIMIT_FSIZE)[1],) * 2)
ME = "app" if os.environ.get("GH_TOKEN") else "owner"
FILL = ("Add the reader", "Reads the file.\n\nThanks @octofriend for the report")
REPO = "octo/repo"


RECEIVED = {}  # every text this call read, by flag or field
atexit.register(lambda: RECEIVED and (STATE / "received.jsonl").open("a").write(json.dumps(RECEIVED) + "\n"))


def stop(line, code=1):
    print(line, file=sys.stderr)
    sys.exit(code)


def load():
    path = STATE / "posts.json"
    return json.loads(path.read_text()) if path.exists() else []


def save(posts):
    scratch = STATE / f"posts.{os.getpid()}"
    scratch.write_text(json.dumps(posts))
    scratch.replace(STATE / "posts.json")


def written(post):
    """The post is on GitHub; its reply may never arrive."""
    if os.environ.get("FAKE_GH_LOSE_REPLY"):
        stop("error connecting to api.github.com: connection reset by peer")
    return post


def checked(body, blank_ok=True):
    if len(body) > 65536:
        stop("GraphQL: Body is too long (maximum is 65536 characters)")
    if not blank_ok and not body.strip():
        stop("GraphQL: Body cannot be blank")
    return body


def add(kind, repo, body, title=None, on=None):
    posts = load()
    n = 1 + max((p["n"] for p in posts), default=0)
    number = on if on is not None else n
    on_pull = kind == "pr" or any(p["n"] == on and p["kind"] == "pr" for p in posts) or kind.startswith("review")
    url = f"https://github.com/{repo}/{'pull' if on_pull else 'issues'}/{number}"
    url += {"comment": f"#issuecomment-{n}", "review": f"#pullrequestreview-{n}",
            "review comment": f"#discussion_r{n}"}.get(kind, "")
    post = {"n": n, "kind": kind, "repo": repo, "on": on, "title": title, "body": body, "login": ME,
            "html_url": url}
    save(posts + [post])
    return written(post)


def change(match, **fields):
    posts = load()
    found = [p for p in posts if match(p)]
    if not found:
        stop("HTTP 404: Not Found")
    found[-1].update({k: v for k, v in fields.items() if v is not None}, edited_by=ME)
    save(posts)
    return written(found[-1])


def number_of(word, kind="pr"):
    if word is None:
        return [p["n"] for p in load() if p["kind"] == kind][-1]  # this branch's pull request
    return int(re.search(r"(\d+)$", word)[1])


def read_body(args):
    if args.body_file:
        data = sys.stdin.buffer.read() if args.body_file == "-" else Path(args.body_file).read_bytes()
        RECEIVED["body"] = data.decode("utf-8", "replace")
        return RECEIVED["body"]
    if args.body is not None:
        RECEIVED["body"] = args.body
    return args.body


def said(argv, *flags):
    """A verb that sends a text and posts nothing this file keeps: close, reopen, merge,
    revert, release edit. Its texts go to received.jsonl."""
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("-R", "--repo")
    for short, long in flags:
        p.add_argument(*[f for f in (short, long) if f])
    p.add_argument("on", nargs="*")
    a = p.parse_known_args(argv)[0]
    for key, value in vars(a).items():
        if key in ("body_file", "notes_file") and value:
            RECEIVED[key[:-5]] = (sys.stdin.buffer.read() if value == "-" else Path(value).read_bytes()).decode()
        elif key not in ("repo", "on") and value is not None:
            RECEIVED[key] = value


def release(argv):
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("-R", "--repo", default=os.environ.get("GH_REPO", REPO))
    p.add_argument("-t", "--title")
    p.add_argument("-n", "--notes", dest="body")
    p.add_argument("-F", "--notes-file", dest="body_file")
    p.add_argument("tag")
    a = p.parse_args(argv)
    if a.title is not None:
        RECEIVED["title"] = a.title
    posts = load()
    url = f"https://github.com/{a.repo}/releases/tag/{a.tag}"
    post = {"n": len(posts) + 1, "kind": "release", "repo": a.repo, "on": None, "title": a.title,
            "body": read_body(a) or "", "login": ME, "html_url": url}
    save(posts + [post])
    print(url)


def verb(group, name, argv):
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("-R", "--repo", default=os.environ.get("GH_REPO", REPO))
    p.add_argument("-b", "--body")
    p.add_argument("-F", "--body-file")
    p.add_argument("on", nargs="*")
    if name in ("create", "edit"):
        p.add_argument("-t", "--title")
        p.add_argument("--add-label")
        p.add_argument("--add-reviewer")
        p.add_argument("-l", "--label")
    if name == "create":
        p.add_argument("-d", "--draft", action="store_true")
        p.add_argument("-f", "--fill", action="store_true")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("-B", "--base")
        p.add_argument("-H", "--head")
        p.add_argument("-T", "--template")
    if name == "comment":
        p.add_argument("--edit-last", action="store_true")
        p.add_argument("--create-if-none", action="store_true")
        p.add_argument("--delete-last", action="store_true")
        p.add_argument("--yes", action="store_true")
    if name == "review":
        p.add_argument("-a", "--approve", action="store_true")
        p.add_argument("-c", "--comment", action="store_true")
        p.add_argument("-r", "--request-changes", action="store_true")
    if name == "view":
        p.add_argument("--json")
    if name == "list":
        p.add_argument("-S", "--search")
    a = p.parse_args(argv)
    if getattr(a, "title", None) is not None:
        RECEIVED["title"] = a.title
    where = re.search(r"github\.com/([^/]+/[^/]+)/", a.on[0]) if a.on else None
    repo = where[1] if where else a.repo
    on = a.on[0] if a.on else None
    body = read_body(a)

    if name == "list":
        print("[]")
    elif name == "view":
        n = number_of(on, group)
        post = next((x for x in load() if x["n"] == n and x["repo"] == repo), None) or stop("not found")
        comments = [{"body": c["body"], "url": c["html_url"], "viewerDidAuthor": c["login"] == ME}
                    for c in load() if c["on"] == n and c["kind"] == "comment"]
        full = {"number": n, "url": post["html_url"], "body": post["body"], "comments": comments}
        print(json.dumps({k: full[k] for k in a.json.split(",")}))
    elif name == "create":
        title = a.title
        if group == "pr" and a.fill:
            title, body = title or FILL[0], FILL[1] if body is None else body
        if title is None or body is None:
            stop("must provide `--title` and `--body` (or `--fill`) when not running interactively")
        if a.dry_run:
            print(f"Would have created a Pull Request with:\ntitle:\t{title}\ndraft:\t{str(a.draft).lower()}\n"
                  f"base:\tmain\nhead:\tside\nmaintainerCanModify:\ttrue\nbody:\n{body}")
            return
        print(add(group, repo, checked(body), title)["html_url"])
    elif name == "edit":
        for one in a.on or [str(number_of(None))]:
            n = number_of(one)
            print(change(lambda x, n=n: x["n"] == n and x["repo"] == repo, title=a.title,
                         body=None if body is None else checked(body))["html_url"])
    elif name == "comment":
        n = number_of(on)
        mine = [c for c in load() if c["on"] == n and c["login"] == ME and c["kind"] == "comment"]
        if a.delete_last:
            save([c for c in load() if c != mine[-1]])
            return
        if body is None:
            stop("flags required when not running interactively: --body, --body-file, --editor, or --web")
        checked(body, blank_ok=False)
        if a.edit_last and not (a.create_if_none and not mine):
            if not mine:
                stop("no comments found for current user")
            print(change(lambda x: x["n"] == mine[-1]["n"], body=body)["html_url"])
        else:
            print(add("comment", repo, body, on=n)["html_url"])
    elif name == "review":
        if not a.approve and not (body or "").strip():
            stop("body cannot be blank for comment review")
        add("review", repo, checked(body or ""), on=number_of(on))
    else:
        stop(f"unknown verb {name}")


def api(argv):
    p = argparse.ArgumentParser(allow_abbrev=False)
    for short, long in (("-X", "--method"), ("-H", "--header"), ("-q", "--jq"), (None, "--input"),
                        (None, "--hostname")):
        p.add_argument(*[f for f in (short, long) if f])
    p.add_argument("--paginate", action="store_true")
    p.add_argument("-f", "--raw-field", action="append", default=[])
    p.add_argument("-F", "--field", action="append", default=[])
    p.add_argument("endpoint")
    a = p.parse_args(argv)
    sent = {}
    for field in a.raw_field:
        key, _, sent[key] = field.partition("=")
    for field in a.field:
        key, _, value = field.partition("=")
        if value.startswith("@"):
            value = sys.stdin.buffer.read().decode() if value == "@-" else Path(value[1:]).read_text()
        sent[key] = value
    if a.input:
        data = sys.stdin.buffer.read() if a.input == "-" else Path(a.input).read_bytes()
        try:
            sent = json.loads(data)
        except ValueError:  # a request body that is not JSON: kept byte for byte
            RECEIVED["input_hex"] = data.hex()
            print("{}")
            return
    RECEIVED.update(sent)
    method = a.method or ("POST" if sent else "GET")
    if a.endpoint == "graphql":
        if "mutation" in sent["query"]:
            post = add("comment", REPO, sent.get("body", ""), on=1)
            print(json.dumps({"data": {"addComment": {"url": post["html_url"]}}}))
        else:
            print('{"data": {}}')
        return
    endpoint = a.endpoint.replace("{owner}/{repo}", REPO).replace("https://api.github.com/", "").strip("/")
    path = re.fullmatch(r"repos/([^/]+/[^/]+?)(?:/(.*?))?(?:\?.*)?", endpoint)
    repo, rest = path[1], path[2] or ""
    posts = load()
    of = {"issues/comments": ("comment",), "pulls/comments": ("review comment",),
          "issues": ("issue", "pr")}.get(rest)
    if not rest:
        answer = os.environ.get("FAKE_GH_VISIBILITY", "public") if a.jq == ".visibility" else {"name": repo}
    elif method == "GET" and (of or re.fullmatch(r"pulls/\d+/reviews", rest)):
        on = None if of else int(rest.split("/")[1])
        answer = [x for x in reversed(posts) if x["repo"] == repo and x["kind"] in (of or ("review",))
                  and on in (None, x["on"])]
    elif method == "GET":
        n = int(rest.split("/")[-1])
        answer = next((x for x in posts if x["n"] == n), None) or stop("HTTP 404: Not Found")
    elif method == "POST" and rest in ("issues", "pulls"):
        answer = add("issue" if rest == "issues" else "pr", repo, checked(sent.get("body") or ""), sent["title"])
    elif method == "POST" and re.fullmatch(r"issues/\d+/comments", rest):
        answer = add("comment", repo, checked(sent.get("body") or "", False), on=int(rest.split("/")[1]))
    elif method == "POST" and re.fullmatch(r"pulls/\d+/reviews", rest):
        answer = add("review", repo, checked(sent.get("body") or ""), on=int(rest.split("/")[1]))
        answer["comments"] = sent.get("comments")
    elif method == "POST" and rest.startswith("statuses/"):
        answer = {"state": sent["state"]}
    elif method == "PUT" and re.fullmatch(r"pulls/\d+/merge", rest):
        answer = {"merged": True, "message": "Pull Request successfully merged"}
    elif method == "POST" and re.fullmatch(r"pulls/\d+/comments(/\d+/replies)?", rest):
        answer = add("review comment", repo, checked(sent.get("body") or "", False), on=int(rest.split("/")[1]))
    else:
        n = int(re.sub(r"/events$", "", rest).split("/")[-1])
        answer = change(lambda x: x["n"] == n, title=sent.get("title"), body=sent.get("body"))
    if a.jq == ".visibility":
        print(answer)
    elif a.jq:
        print(answer[a.jq.lstrip(".")])
    else:
        print(json.dumps(answer))


args = sys.argv[1:]
with open(STATE / "calls.jsonl", "a") as log:
    log.write(json.dumps({"args": args, "login": ME}) + "\n")
with open(STATE / "outputs.jsonl", "a") as log:
    log.write(json.dumps({"args": args, "stdout": [os.fstat(1).st_dev, os.fstat(1).st_ino]}) + "\n")
if os.environ.get("FAKE_GH_OFFLINE"):
    stop("error connecting to api.github.com")
if args == ["--version"]:
    print("gh version 0.0.0 (stand-in)")
elif args[:1] == ["api"]:
    api(args[1:])
elif args[:2] in (["release", "create"], ["release", "new"]):
    release(args[2:])
elif args[:2] == ["release", "edit"]:
    said(args[2:], ("-t", "--title"), ("-n", "--notes"), ("-F", "--notes-file"))
elif args[:2] in (["issue", "close"], ["issue", "reopen"], ["pr", "close"], ["pr", "reopen"]):
    said(args[2:], ("-c", "--comment"))
elif args[:2] == ["pr", "merge"]:
    said(args[2:], ("-t", "--subject"), ("-b", "--body"), ("-F", "--body-file"))
elif args[:2] == ["pr", "revert"]:
    said(args[2:], ("-t", "--title"), ("-b", "--body"), ("-F", "--body-file"))
else:
    flags, names = [], []
    while len(names) < 2:  # `gh -R owner/name pr create`, `gh pr -R owner/name create`
        take = 2 if args[0].startswith("-") else 1
        flags, names = (flags + args[:2], names) if take == 2 else (flags, names + args[:1])
        args = args[take:]
    verb(names[0], {"new": "create"}.get(names[1], names[1]), flags + args)
