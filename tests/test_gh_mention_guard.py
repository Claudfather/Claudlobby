"""The composed name list behind the GitHub mention guard (#1019).

Every fleet bot name is also a real GitHub account — all 21 resolve, 19 of them
to real people and 2 to organizations — so `@teammate` in a PR comment emails a
stranger. One asked us to stop. There is no safe name: an organization is
still an account we do not control. Whether a person-valued field accepts or
rejects one is untested — settling it needs a real assignment attempt.
`claudlobby/_runtime_scripts/gh-mention-guard.sh` rewrites those mentions out of GitHub-bound tool calls;
this covers the list it reads.

The list is the part that rots. A hardcoded one re-breaks the moment a bot is
added (#1009's defect class), and a fleet-scoped one misses cross-fleet
references — which are the majority, since a bot writing about another fleet's
worker has no relationship to that fleet.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from claudlobby.composer import compose_host_bot_handles, compose_host_mention_allowlist
from tests.conftest import constructed_env
from tests.package_fixtures import source_package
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
REWRITTEN_FIELDS = ["body", "title", "commit_message", "message", "comment"]


def _guard(tmp_path: Path, payload: dict, *, missing_handles=False) -> str:
    handles = tmp_path / "bot-handles"
    if not missing_handles:
        handles.write_text("worker-1\nworker-2\n", encoding="utf-8")
    request = tmp_path / "payload.json"
    request.write_text(json.dumps(payload), encoding="utf-8")
    env = constructed_env(
        GH_MENTION_HANDLES_FILE=str(handles),
        GH_MENTION_ALLOWLIST_FILE=str(tmp_path / "mention-allowlist"),
        CLAUDLOBBY_ROOT=str(tmp_path),
    )
    with request.open(encoding="utf-8") as stdin:
        r = subprocess.run(
            ["bash", str(GUARD)], cwd=tmp_path, stdin=stdin,
            capture_output=True, text=True, env=env,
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


def test_a_bash_command_naming_a_github_server_is_still_checked_as_bash(tmp_path):
    # Its text contains `"mcp__github-app__x"`, which once sent it down the MCP
    # branch, where its tool_name (Bash) was allowed unchecked.
    command = 'echo "mcp__github-app__x"; gh issue comment 1 --body "thanks @worker-2"'
    out = _guard(tmp_path, {"tool_name": "Bash", "tool_input": {"command": command}})
    new = json.loads(out)["hookSpecificOutput"]["updatedInput"]["command"]
    assert "@worker-2" not in new
    assert "thanks worker-2" in new and "`" not in new


def test_a_server_that_is_not_github_is_left_alone(tmp_path):
    out = _guard(
        tmp_path,
        {"tool_name": "mcp__plugin_telegram_telegram__reply", "tool_input": {"text": "@worker-2 see github"}},
    )
    assert out == ""


def _bash(command):
    # Only the hook runs. The command stays in the JSON request, even for file inputs.
    return {"tool_name": "Bash", "tool_input": {"command": command}}


@pytest.mark.parametrize("command", [
    'gh pr comment 1 --body "thanks @worker-2"',
    'gh pr comment 1 --body "cc @example-reviewer"',
    'echo "mcp__github-app__x"; gh pr comment 1 --body "thanks @worker-2"',
    'gh api repos/o/r/issues/1/comments \\\n  -f body="thanks @worker-2"',
])
def test_bash_writes_remove_the_sigil_without_adding_backticks(tmp_path, command):
    result = json.loads(_guard(tmp_path, _bash(command)))
    assert result["hookSpecificOutput"]["updatedInput"]["command"] == command.replace("@", "")


def test_missing_handles_make_no_decision(tmp_path):
    command = _bash('gh pr comment 1 -b "@worker-2"')
    assert _guard(tmp_path, command, missing_handles=True) == ""


def test_reads_and_telegram_make_no_decision(tmp_path):
    assert _guard(tmp_path, _bash("gh pr view 1 --json body")) == ""
    assert _guard(tmp_path, _bash('tg-post.sh "done @worker-2"')) == ""


def test_mentions_in_mcp_bodies_obey_the_allowlist_and_closed_fences(tmp_path):
    (tmp_path / "mention-allowlist").write_text("example-reviewer\n")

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


_REVIEW = "gh api -X POST repos/o/r/pulls/1/reviews"
_COMMENT = "gh api -X POST repos/o/r/issues/1/comments"
_RELATIVE = f"{_REVIEW} --input review.json"
_CONTINUED = _REVIEW + " \\\n  --input "


@pytest.fixture
def guard_files(tmp_path):
    (tmp_path / "sub").mkdir()
    clean = "ordinary body\nno mentions\n"
    dirty = "intro\nthanks worker-2 and @example-other\n"
    for directory, text in [(tmp_path, clean), (tmp_path / "sub", dirty)]:
        (directory / "body.md").write_text(text)
        (directory / "review.json").write_text(json.dumps({"event": "COMMENT", "body": text}))
    (tmp_path / "line.json").write_text(json.dumps({"body": "verdict\n@worker-2 please review\n"}))
    return tmp_path


@pytest.mark.parametrize("command", [
    'gh issue comment 1 --body-file {root}/body.md',
    'gh issue comment 1 --body-file "{root}/body.md"',
    'ls && gh pr comment 1 --body-file body.md',
    _REVIEW + " --input {root}/review.json",
    "cd sub && " + _REVIEW + " --input {root}/review.json",
    _RELATIVE + " --jq .html_url",
    _CONTINUED + "review.json",
])
def test_inspectable_files_without_mentions_pass(guard_files, command):
    assert _guard(guard_files, _bash(command.format(root=guard_files))) == ""


@pytest.mark.parametrize("command", [
    "gh issue comment 1 --body-file {root}/sub/body.md",
    "gh issue comment 1 --body-file={root}/sub/body.md",
    "gh issue comment 1 --notes-file {root}/sub/body.md",
    'gh issue comment 1 --body-file "{root}/sub/body.md"',
    "gh issue comment 1 --body-file '{root}/sub/body.md'",
    'gh issue comment 1 --body-file="{root}/sub/body.md"',
    'gh api repos/o/r/issues/1/comments -F body=@"{root}/sub/body.md"',
    "cat x | gh issue comment 1 --body-file -",
    _REVIEW + " --input {root}/sub/review.json",
    _COMMENT + " --input {root}/sub/review.json",
    _REVIEW + " --input={root}/sub/review.json",
    _REVIEW + " --input {root}/line.json",
    _REVIEW + " --input {root}/missing.json",
    "jq -Rs . x.md | " + _COMMENT + " --input -",
    "jq -Rs . x.md > {root}/review.json; " + _REVIEW + " --input {root}/review.json",
    "cd sub && " + _REVIEW + " --input {root}/sub/review.json",
    _REVIEW + " --input sub/review.json",
    _CONTINUED + "sub/review.json",
])
def test_unverifiable_or_mentioning_files_are_refused_without_edits(guard_files, command):
    files = [*guard_files.rglob("*.md"), *guard_files.rglob("*.json")]
    before = {p: p.read_bytes() for p in files}
    response = _guard(guard_files, _bash(command.format(root=guard_files)))
    assert json.loads(response)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert {p: p.read_bytes() for p in files} == before


@pytest.mark.parametrize("command", [
    "cd sub && " + _RELATIVE,
    "cd sub && gh pr comment 1 --body-file body.md",
    "pushd sub && " + _RELATIVE,
    f"(cd sub && {_RELATIVE})",
    f"bash -c 'cd sub && {_RELATIVE}'",
    "source env.sh && " + _RELATIVE,
    "env -C sub " + _RELATIVE,
    "ls && " + _RELATIVE,
    _RELATIVE + " && cd sub",
])
def test_uncertain_directory_cannot_use_a_clean_twin(guard_files, command):
    response = json.loads(_guard(guard_files, _bash(command)))["hookSpecificOutput"]
    assert response["permissionDecision"] == "deny"
    assert "absolute path" in response["permissionDecisionReason"]


@pytest.mark.parametrize("path", ['"$D/review.json"', "~/review.json", "sub/revie*.json", '"$(ls sub/*.json)"'])
def test_runtime_paths_are_refused_with_a_reason(guard_files, path):
    response = _guard(guard_files, _bash(f"{_REVIEW} --input {path}"))
    decision = json.loads(response)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "built when the command runs" in decision["permissionDecisionReason"]
