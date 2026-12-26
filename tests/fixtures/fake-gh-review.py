#!/usr/bin/env python3
"""A stand-in for `gh` and one pull request on GitHub, for `claudlobby task review` (#2188).

It answers the four calls that command makes, from $FAKE_GITHUB/state.json, and refuses any other. What it is
sent stays there. ``broken`` in the state names what fails: "review" (GitHub refuses it), "login" (GitHub doesn't
take the login), "answer" (GitHub has the review and its answer is lost), "status" (a server error), "no right" and
"not shown" (the login may not set a status), "refused" (GitHub refuses the status) and "limit" (a rate limit). It
never opens a network connection."""

import json
import os
from pathlib import Path
import re
import sys

STATE = Path(os.environ["FAKE_GITHUB"]) / "state.json"
state = json.loads(STATE.read_text())
args = sys.argv[1:]
REPO, N = state["repo"], state["number"]


def stop(line):
    STATE.write_text(json.dumps(state))
    print(line, file=sys.stderr)
    sys.exit(1)


def sent():
    return json.loads(sys.stdin.read())


state["calls"].append(args)
if args[:3] == ["pr", "view", str(N)] and args[3:6] == ["--repo", REPO, "--json"]:
    fields = {"number": N, "title": "T", "headRefOid": state["head"], "state": state["state"], "comments": [],
              "createdAt": state["created"], "author": {"login": state["author"]}, "reviews": state["reviews"]}
    answer = {name: fields[name] for name in args[6].split(",")}
elif args[:2] == ["api", "--paginate"] and args[2] == f"repos/{REPO}/pulls/{N}/reviews?per_page=100":
    answer = [{"id": n, "node_id": review["id"], "html_url": f"https://github.com/{REPO}/pull/{N}#pullrequestreview-{n}"}
              for n, review in enumerate(state["reviews"], 1)]
elif args == ["api", "--method", "POST", f"repos/{REPO}/pulls/{N}/reviews", "--input", "-"]:
    if state["broken"] in ("review", "login"):
        stop("gh: Validation Failed (HTTP 422)" if state["broken"] == "review" else "gh: Bad credentials (HTTP 401)")
    given, n = sent(), len(state["reviews"]) + 1
    state["sent"].append(given)
    at = f"{state['created'][:11]}12:00:{n:02}Z"
    state["reviews"].append({"id": f"PRR_{n}", "body": given["body"] + state["signature"], "submittedAt": at,
                             "author": {"login": state["me"]}, "state": "COMMENTED"})
    if state["broken"] == "answer":
        stop("error connecting to api.github.com")
    answer = {"id": n, "node_id": f"PRR_{n}", "submitted_at": at, "user": {"login": state["me"] + "[bot]"},
              "html_url": f"https://github.com/{REPO}/pull/{state.get('elsewhere') or N}#pullrequestreview-{n}"}
elif args[:3] == ["api", "--method", "POST"] and re.fullmatch(f"repos/{REPO}/statuses/[0-9a-f]{{40}}", args[3]):
    refusals = {"status": "gh: Server Error (HTTP 502)", "no right": "gh: Resource not accessible by integration (HTTP 403)",
                "not shown": "gh: Not Found (HTTP 404)", "refused": "gh: Validation Failed (HTTP 422)",
                "limit": "gh: API rate limit exceeded (HTTP 403)"}
    if state["broken"] in refusals:
        stop(refusals[state["broken"]])
    answer = sent()
    state["statuses"].append({"commit": args[3][-40:], **answer})
else:
    stop(f"stand-in gh: no such call: {args}")
STATE.write_text(json.dumps(state))
print(json.dumps(answer))
