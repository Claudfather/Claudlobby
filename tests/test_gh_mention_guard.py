"""The composed name list behind the GitHub mention guard (#1019).

Every fleet bot name is also a real GitHub account — all 21 resolve, 19 of them
to real people and 2 to organizations — so `@teammate` in a PR comment emails a
stranger. One asked us to stop. There is no safe name: an organization is
still an account we do not control. Whether a person-valued field accepts or
rejects one is untested — settling it needs a real assignment attempt.
`claudlobby/_runtime_scripts/gh-mention-guard.sh` rewrites those mentions out of the GitHub
server's tools, and each bot's `tools/gh` out of what it sends with `gh`
(tests/test_github_signature.py); this covers the list both read, and the hook.

The list is the part that rots. A hardcoded one re-breaks the moment a bot is
added (#1009's defect class), and a fleet-scoped one misses cross-fleet
references — which are the majority, since a bot writing about another fleet's
worker has no relationship to that fleet.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from claudlobby.composer import compose_host_bot_handles, compose_host_mention_allowlist
from tests.conftest import constructed_env
from tests.package_fixtures import source_package
from tests.test_credential_echo_guard import (
    LONGER,
    SHORT_AND_LONG,
    TEXT,
    _beside_a_quick_decider,
    _breadcrumbs,
    _file_size_limit_zero,
    _path_with_a_jq_that_fails_on,
)
from claudlobby.paths import Paths


def _host(tmp_path: Path, fleets: dict[str, list[str]]) -> Path:
    for name, bots in fleets.items():
        d = tmp_path / "local" / name
        d.mkdir(parents=True)
        body = "\n".join(f"    {b}: {{expertise: [eng]}}" for b in bots)
        (d / "fleet.yaml").write_text(
            f"fleet:\n  name: {name}\n  bots:\n{body}\n", encoding="utf-8"
        )
    return tmp_path


def _handles(tmp_path: Path) -> list[str]:
    out = compose_host_bot_handles(Paths(root=tmp_path, package=source_package()), output_dir=tmp_path / "out")
    return out.read_text().split()


def test_covers_every_fleet_on_the_host_not_just_one(tmp_path):
    """The requirement that makes this useful: cross-fleet mentions dominate."""
    _host(tmp_path, {"alpha": ["ravi", "dara"], "beta": ["lead", "worker-2"]})
    assert _handles(tmp_path) == ["dara", "lead", "ravi", "worker-2"]


def test_a_new_bot_is_covered_with_no_code_change(tmp_path):
    """A hardcoded list would re-break here — that is the whole point."""
    _host(tmp_path, {"alpha": ["ravi"]})
    assert _handles(tmp_path) == ["ravi"]
    (tmp_path / "local" / "alpha" / "fleet.yaml").write_text(
        "fleet:\n  manager: ravi\n  name: alpha\n  bots:\n    ravi: {}\n    newbot: {}\n", encoding="utf-8"
    )
    assert _handles(tmp_path) == ["newbot", "ravi"]


def test_hyphenated_bot_names_are_admitted(tmp_path):
    """`worker-1` is a real bot-name shape (fleet.yaml.example uses it).

    An identifier filter that forbids hyphens would drop exactly those bots from
    the guard while the manifest still looked populated.
    """
    _host(tmp_path, {"alpha": ["worker-1", "reviewer-1"]})
    assert _handles(tmp_path) == ["reviewer-1", "worker-1"]


def test_regex_unsafe_names_are_excluded(tmp_path):
    """The names are spliced into a regex alternation in shell — anything with
    metacharacters or whitespace must never reach it."""
    _host(tmp_path, {"alpha": ["ravi"]})
    (tmp_path / "local" / "alpha" / "fleet.yaml").write_text(
        'fleet:\n  manager: ravi\n  name: alpha\n  bots:\n    ravi: {}\n    "a.b": {}\n'
        '    "x y": {}\n    "-lead": {}\n',
        encoding="utf-8",
    )
    assert _handles(tmp_path) == ["ravi"]


def test_a_broken_sibling_manifest_does_not_empty_the_list(tmp_path):
    """One fleet's bad YAML must not disarm the guard for every other fleet.

    Regression: the first cut wrapped the read in a bare `except Exception`, so
    a missing `import yaml` raised NameError on EVERY fleet and was swallowed as
    "all manifests are broken". The guard composed an EMPTY list and would have
    protected nothing, silently — caught only by running it against the real
    host and seeing 0 handles where 21 were expected.
    """
    _host(tmp_path, {"alpha": ["ravi"], "beta": ["lead"]})
    (tmp_path / "local" / "beta" / "fleet.yaml").write_text("fleet: [oops\n", encoding="utf-8")
    assert _handles(tmp_path) == ["ravi"]


def test_no_fleets_yields_an_empty_but_present_manifest(tmp_path):
    """Present-and-empty is distinguishable by the hook from absent; absent is
    what makes it fail open and complain."""
    (tmp_path / "local").mkdir()
    out = compose_host_bot_handles(Paths(root=tmp_path, package=source_package()), output_dir=tmp_path / "out")
    assert out.is_file() and out.read_text() == ""


def test_standalone_handles_ignore_unrelated_malformed_allowlist(tmp_path):
    _host(tmp_path, {"alpha": ["helper"]})
    with (tmp_path / "local/alpha/fleet.yaml").open("a") as manifest:
        manifest.write("  github:\n    mention_allowlist: true\n")
    assert _handles(tmp_path) == ["helper"]


def test_standalone_allowlist_ignores_unrelated_malformed_bots(tmp_path):
    _host(tmp_path, {"alpha": []})
    (tmp_path / "local/alpha/fleet.yaml").write_text(
        "fleet:\n  name: alpha\n  bots: true\n  github:\n    mention_allowlist: [reviewer]\n")
    path = compose_host_mention_allowlist(Paths(root=tmp_path, package=source_package()), output_dir=tmp_path / "out")
    assert path.read_text().split() == ["reviewer"]


# --- the hook itself, for every GitHub server (#3399, 1a) --------------------
# The guard matched only `mcp__github__`, so the App's `mcp__github-app__*`
# tools posted mentions untouched. Payloads go in through files, never through
# a command line: the guard can rewrite its own test input (#1036).

GUARD = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/gh-mention-guard.sh"
GITHUB_SERVERS = ["github", "github-app", "plugin_github_github"]
REWRITTEN_FIELDS = ["body", "title", "commit_title", "commit_message", "message", "comment"]


def _guard(tmp_path: Path, payload: dict, *, missing_handles=False, guard=GUARD, before=None, **rules) -> str:
    host = tmp_path / "runtime" / "_host"
    host.mkdir(parents=True, exist_ok=True)
    if not missing_handles:
        (host / "bot-handles").write_text("worker-1\nworker-2\n", encoding="utf-8")
    request = tmp_path / "payload.json"
    request.write_text(json.dumps(payload), encoding="utf-8")
    env = constructed_env(**{"CLAUDLOBBY_ROOT": str(tmp_path), **rules})
    with request.open(encoding="utf-8") as stdin:
        r = subprocess.run(
            ["bash", str(guard)], cwd=tmp_path, stdin=stdin,
            capture_output=True, text=True, env=env, preexec_fn=before,
        )
    assert r.returncode == 0, r.stderr
    return r.stdout


def _rewritten(tmp_path: Path, server: str, field: str) -> str:
    out = _guard(
        tmp_path,
        {"tool_name": f"mcp__{server}__add_issue_comment", "tool_input": {field: "thanks @worker-2"}},
    )
    return json.loads(out)["hookSpecificOutput"]["updatedInput"][field]


@pytest.mark.parametrize("server", GITHUB_SERVERS)
def test_every_github_server_has_its_mentions_rewritten(tmp_path, server):
    assert _rewritten(tmp_path, server, "body") == "thanks `worker-2`"


@pytest.mark.parametrize("field", REWRITTEN_FIELDS)
def test_every_text_field_of_the_apps_server_is_rewritten(tmp_path, field):
    assert _rewritten(tmp_path, "github-app", field) == "thanks `worker-2`"


@SHORT_AND_LONG
def test_a_mention_is_rewritten_in_a_short_and_a_long_text(tmp_path, more, rules):
    payload = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"body": "thanks @worker-2" + more}}
    out = _guard(tmp_path, payload, before=_file_size_limit_zero, **rules)
    assert out
    assert json.loads(out)["hookSpecificOutput"]["updatedInput"] == {"body": "thanks `worker-2`" + more}


def test_an_answer_counts_when_its_input_was_not_read_to_the_end(tmp_path):
    lone = _beside_a_quick_decider(tmp_path, GUARD, "mention-rewrite.py", '{"body": "other"}')
    payload = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"body": "@worker-2" + LONGER}}
    out = _guard(tmp_path, payload, guard=lone)
    assert out
    assert json.loads(out)["hookSpecificOutput"]["updatedInput"] == {"body": "other"}


def test_the_rewrite_reaches_jq_through_the_pipe(tmp_path):
    payload = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"body": "thanks @worker-2 " + TEXT}}
    out = _guard(tmp_path, payload)
    assert out
    assert json.loads(out)["hookSpecificOutput"]["updatedInput"] == {"body": "thanks `worker-2` " + TEXT}


def test_an_answer_that_is_not_built_leaves_a_breadcrumb(tmp_path):
    lone = _beside_a_quick_decider(tmp_path, GUARD, "mention-rewrite.py", '{"body": "other"}')
    log, path = _breadcrumbs(tmp_path), _path_with_a_jq_that_fails_on("updatedInput", tmp_path)
    payload = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"body": "@worker-2"}}
    assert _guard(tmp_path, payload, guard=lone, PATH=path) == ""
    assert "answer not built" in log.read_text()


def test_a_bash_command_is_left_to_the_bots_gh(tmp_path):
    """`gh` is the wrapper's: the hook makes no decision on Bash, even when the text
    names a GitHub server."""
    command = 'echo "mcp__github-app__x"; gh issue comment 1 --body "thanks @worker-2"'
    assert _guard(tmp_path, {"tool_name": "Bash", "tool_input": {"command": command}}) == ""


def test_the_hook_is_matched_to_the_github_servers_tools_only():
    import re

    import yaml

    for source in ("claudlobby/system.yaml", "system.yaml.example"):
        hooks = yaml.safe_load((GUARD.parents[2] / source).read_text())["defaults"]["hooks"]["PreToolUse"]
        matcher, = [h["matcher"] for h in hooks if "gh-mention-guard.sh" in json.dumps(h)]
        for tool in ("mcp__github__add_issue_comment", "mcp__github-app__create_pull_request",
                     "mcp__plugin_github_github__update_issue"):
            assert re.fullmatch(matcher, tool), (source, tool)
        for tool in ("Bash", "mcp__plugin_telegram_telegram__reply", "Write"):
            assert not re.fullmatch(matcher, tool), (source, tool)


def test_a_server_that_is_not_github_is_left_alone(tmp_path):
    out = _guard(
        tmp_path,
        {"tool_name": "mcp__plugin_telegram_telegram__reply", "tool_input": {"text": "@worker-2 see github"}},
    )
    assert out == ""


@pytest.mark.parametrize("rules, missing", [({}, True), ({"CLAUDLOBBY_ROOT": ""}, False)])
def test_missing_handles_make_no_decision_and_are_recorded(tmp_path, rules, missing):
    """Without a CLAUDLOBBY_ROOT the lists are missing too: the folder a bot works in is not the computer's."""
    for name in (GUARD.name, "mention-rewrite.py"):
        shutil.copy(GUARD.parent / name, tmp_path)
    log = _breadcrumbs(tmp_path)
    payload = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"body": "@worker-2"}}
    assert _guard(tmp_path, payload, missing_handles=missing, guard=tmp_path / GUARD.name, **rules) == ""
    assert "no bot-handles manifest" in log.read_text()


def test_the_names_are_this_computers_own_whatever_a_setting_says(tmp_path):
    (tmp_path / "elsewhere").write_text("worker-2\nsomebody\n")
    payload = {"tool_name": "mcp__github__add_issue_comment", "tool_input": {"body": "@worker-2 and @somebody"}}
    out = _guard(tmp_path, payload, GH_MENTION_HANDLES_FILE="/dev/null",
                 GH_MENTION_ALLOWLIST_FILE=str(tmp_path / "elsewhere"))
    assert json.loads(out)["hookSpecificOutput"]["updatedInput"]["body"] == "`worker-2` and `somebody`"


def test_mentions_in_mcp_bodies_obey_the_allowlist_and_closed_fences(tmp_path):
    host = tmp_path / "runtime" / "_host"
    host.mkdir(parents=True)
    (host / "mention-allowlist").write_text("example-reviewer\n")

    def comment(body):
        return _guard(tmp_path, {
            "tool_name": "mcp__github__add_issue_comment",
            "tool_input": {"owner": "o", "repo": "r", "body": body},
        })

    assert comment("cc @example-reviewer") == ""
    assert comment("x\n```\n@worker-2 in a closed fence\n```\ny") == ""
    for body, expected in [
        ("@worker-2 and @worker-1 found it", "`worker-2` and `worker-1` found it"),
        ("see @ExampleReviewer @example-other @444000123", "see `ExampleReviewer` `example-other` `444000123`"),
        ("a\n```\n@worker-2 after an unclosed fence", "a\n```\n`worker-2` after an unclosed fence"),
    ]:
        updated = json.loads(comment(body))["hookSpecificOutput"]["updatedInput"]
        assert updated["body"] == expected
