"""Tests for library/skills/printify — the first skill to ship an executable helper.

Wrapped in Python so CI enforces it (the #723 shell-tests-not-in-CI lesson).
Four surfaces:

  - ``printify/test.sh``: the skill's own suite, run with the PRINTIFY_* env
    scrubbed so only the hermetic arm executes — the write-door ``--dry-run``
    payload/coverage assertions run off ``fixtures/``, zero creds, zero network.
  - The **execute bit**, in the git index. Skills are symlinked rather than
    rendered, so ``printify_api.sh`` runs at whatever mode git recorded. A
    helper checked in 100644 is a skill that cannot run on a fresh clone.
  - The **env contract**. library/connectors/printify/connector.yaml declares
    it once, for the skill and for the deprecated MCP server — pin it against
    what the script reads, or they drift apart silently.
  - The **grants**. The skill's reads run without a prompt and its writes ask,
    so its ``tool_grants`` must allow every read call it documents and no write.

Why not ``tests/test_sh_suites.py``: that glob covers ``tests/test_*.sh`` and
passes the ambient env, on a contract that a suite never reaches a real service.
This suite lives beside the skill (it resolves ``fixtures/`` relative to itself,
and a fleet overlay ships the pair together) and deliberately *keeps* a live arm
that activates when real credentials are present. Scrubbing the credentials in
the subprocess env is what makes it CI-safe, so it needs this wrapper rather
than that glob. Do not move it without moving the scrub.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from claudlobby import connectors
from claudlobby.loader import frontmatter_error, parse_frontmatter
from tests.conftest import make_paths, shipped_servers

REPO_DIR = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_DIR / "library" / "skills" / "printify"
SCRIPT = SKILL_DIR / "printify_api.sh"
SUITE = SKILL_DIR / "test.sh"

# The suite's write-door assertions build and inspect JSON with jq.
needs_jq = pytest.mark.skipif(
    shutil.which("jq") is None,
    reason="jq not installed — write-door dry-run assertions need it",
)


@pytest.fixture(scope="module")
def hermetic_run() -> subprocess.CompletedProcess:
    """One run of the skill's suite with every Printify credential stripped.

    Scrubbing is what keeps CI hermetic: with no token the suite's live-smoke
    arm prints ``skip`` instead of calling the API, so a developer box that
    happens to export real creds cannot turn this into a live test. Module
    scope because the suite is deterministic — the assertions below read two
    different facts off the same observation, they do not need two runs.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PRINTIFY_API_KEY", "PRINTIFY_API_TOKEN", "PRINTIFY_SHOP_ID")
    }
    return subprocess.run(
        ["bash", str(SUITE)],
        cwd=SKILL_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("status, expected_exit, bad_row", [
    pytest.param(200, 0, False, marks=needs_jq),
    pytest.param(401, 3, False, marks=needs_jq),
    pytest.param(500, 5, False, marks=needs_jq),
    pytest.param(None, 2, False, id="no-jq"),
    pytest.param(200, 1, True, marks=needs_jq, id="malformed-summary-field"),
])
def test_orders_returns_only_a_summary(tmp_path, status, expected_exit, bad_row):
    # The bot has permission to run orders, without a separate shell grant for jq.
    for tool in ["bash", "mktemp", "rm", "head", "cat"] + (["jq"] if status else []):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\necho request >> calls\nprintf "%s\\n%s" "$BODY" "$STATUS"\n')
    curl.chmod(0o700)
    order = {"id": "sample", "status": "on-hold", "line_items": [{}],
             "address_to": {"email": "private@example.invalid"}}
    rows = [order]
    if bad_row:
        rows.append({**order, "id": order["address_to"]})
    result = subprocess.run(
        [SCRIPT, "orders", "10"], cwd=tmp_path, text=True, capture_output=True, timeout=10,
        env={"PATH": str(tmp_path), "TMPDIR": str(tmp_path), "PRINTIFY_API_KEY": "dummy",
             "PRINTIFY_SHOP_ID": "888", "BODY": json.dumps({"data": rows}), "STATUS": str(status or 200)},
    )
    assert result.returncode == expected_exit
    assert "private@example.invalid" not in result.stdout + result.stderr
    if expected_exit == 0:
        assert json.loads(result.stdout) == {"total": 1, "orders": [
            {"id": "sample", "shop_order_label": None, "status": "on-hold", "created_at": None, "line_items": 1},
        ]}
    else:
        assert result.stdout == ""
    assert (tmp_path / "calls").exists() == (status is not None)
    assert not list(tmp_path.glob("tmp.*"))


@needs_jq
def test_skill_suite_passes_hermetically(hermetic_run):
    assert hermetic_run.returncode == 0, (
        f"printify test.sh failed:\n{hermetic_run.stdout}\n{hermetic_run.stderr}"
    )
    assert re.search(r"\b0 failed\b", hermetic_run.stdout), (
        f"expected 0 failures:\n{hermetic_run.stdout}"
    )


@needs_jq
def test_suite_skips_live_smoke_without_creds(hermetic_run):
    """The credential-free run must reach the skip, not an authenticated call."""
    assert "skip - live smoke" in hermetic_run.stdout, (
        f"live smoke did not self-skip:\n{hermetic_run.stdout}"
    )


@needs_jq
def test_multi_fetch_regression_runs_without_creds(hermetic_run):
    """The crash-class regression must be covered in *this* CI, which has no creds.

    A door that calls api_get twice in one scope used to die with "cfg: unbound
    variable" (a RETURN trap re-firing on the caller's return). That regression
    was originally guarded only inside the live-creds block — so in an OSS repo
    it skipped and the suite went green with the bug present, which reads as
    coverage without being it. Pin that the hermetic arm actually ran: without
    this, moving the check back behind the credential gate is a silent no-op.
    """
    assert (
        "ok   - hermetic: two api_get calls in one door scope" in hermetic_run.stdout
    ), "the credential-free multi-fetch regression did not run:\n" + hermetic_run.stdout


def test_helper_is_executable_in_the_git_index():
    """Skills are symlinked, never rendered — the mode ships from the index.

    ``library/tools/`` chmods its rendered output to 0755 at generate time; a
    skill-dir helper has no such step, so 100755 in git is the only thing
    standing between a fresh clone and a non-runnable skill.
    """
    r = subprocess.run(
        ["git", "ls-files", "-s", "--", "library/skills/printify"],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:  # not a git checkout (sdist) — filesystem bit still applies
        pytest.skip("not a git checkout")
    seen = 0
    for line in r.stdout.splitlines():
        mode, _, _, tracked = line.split()
        if tracked.endswith(".sh"):  # positive-only: other assets may legitimately vary
            seen += 1
            assert mode == "100755", f"{tracked} is {mode}, expected 100755"
    assert seen == 2, f"expected 2 tracked .sh helpers, found {seen}"


@pytest.mark.parametrize("script", [SCRIPT, SUITE], ids=lambda p: p.name)
def test_helper_executable_on_disk(script):
    """The sdist path, where the git-index check above skips."""
    assert os.access(script, os.X_OK), f"{script.name} is not executable"


def test_env_contract_is_what_the_script_reads():
    """The integration declares the skill's env contract, and the deprecated MCP
    server needs the same vars, so a bot moving off the MCP keeps its .env.

    Every declared var must be one the script actually reads.
    """
    declared = set(connectors.find_guide(make_paths(REPO_DIR), "printify").keys)
    assert declared == set(shipped_servers()["printify"].keys)
    body = SCRIPT.read_text()
    # Braced and bare forms both count — the script uses ${PRINTIFY_API_KEY:-}
    # and bare $PRINTIFY_FIXTURE_VARIANTS.
    read_by_script = set(re.findall(r"\$\{?(PRINTIFY_[A-Z_]+)", body))
    assert declared <= read_by_script, (
        f"the env contract declares {sorted(declared - read_by_script)}, "
        "which printify_api.sh never reads — the contract has drifted"
    )


def test_skill_frontmatter_parses_and_names_the_skill():
    """library/skills/README.md: SKILL.md uses Claude Code's native frontmatter.

    Parsed through the production reader, not a regex, so this fails on YAML
    the compositor would itself reject.
    """
    text = (SKILL_DIR / "SKILL.md").read_text()
    assert frontmatter_error(text) is None, frontmatter_error(text)
    meta, _ = parse_frontmatter(text)
    assert meta.get("name") == SKILL_DIR.name
    assert meta.get("description", "").strip()


def test_write_doors_are_draft_first():
    """The skill's central safety promise: create/migrate never auto-publish.

    ``door_publish`` is the only door that may reach the publish endpoint, and
    the shell suite proves at runtime that it refuses without ``--yes``. This
    pins the structural half: nothing *above* that door touches publish.json —
    which also covers the shared write helpers create/migrate delegate to.
    """
    body = SCRIPT.read_text()
    before_publish_door = body[: body.index("door_publish()")]
    assert "publish.json" not in before_publish_door, (
        "a door or shared helper other than door_publish reaches publish.json"
    )


def test_fixtures_are_synthetic():
    """Fixtures are sample data, never a live-store export.

    The write-door dry-run assertions read these; a real product id or a real
    image URL slipping in would put store data in a public repo.
    """
    for fixture in sorted((SKILL_DIR / "fixtures").glob("*.json")):
        raw = fixture.read_text()
        json.loads(raw)  # must parse
        for host in ("printify.com", "cdn.shopify.com"):
            assert host not in raw, f"{fixture.name} references a live host ({host})"


HELPER = ".claude/skills/printify/printify_api.sh"
READ_DOORS = ("status", "products", "product", "orders", "order", "raw", "help")
WRITE_DOORS = ("create", "migrate", "publish")


def _grant_allows(grant: str, command: str) -> bool:
    """A ``Bash(...)`` grant's wildcard as measured on Claude Code 2.1.281: ``*``
    matches any run of characters, and a trailing `` *`` also matches nothing, so
    ``Bash(x status *)`` allows ``x status`` and ``x status 2`` but not ``x statuses``."""
    spec = re.fullmatch(r"Bash\((.*)\)", grant)
    assert spec, grant
    body = spec.group(1)
    tail = body.endswith(" *")
    head = body[:-2] if tail else body
    pattern = ".*".join(re.escape(part) for part in head.split("*"))
    return re.fullmatch(pattern + (r"(?: .*)?" if tail else ""), command) is not None


def _skill_grants() -> list[str]:
    meta, _ = parse_frontmatter((SKILL_DIR / "SKILL.md").read_text())
    return meta["tool_grants"]


def test_briefing_checks_local_orders_help_before_requesting_orders(tmp_path):
    # A team can update SKILL.md without updating the helper. Check the installed
    # executable's description with no credentials, jq or network client.
    for tool in ("bash", "sed"):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    help_text = subprocess.check_output(
        [SCRIPT, "help"], env={"PATH": str(tmp_path)}, text=True, timeout=10,
    )
    summary = "recent order summaries (requires jq, no customer details)"
    assert any(line.strip().startswith("orders [limit]") and summary in line
               for line in help_text.splitlines())
    briefing = (SKILL_DIR.parent / "briefing" / "SKILL.md").read_text()
    assert briefing.index(f"{HELPER} help") < briefing.index(summary) < briefing.index(f"{HELPER} orders 10")
    assert "skip the orders request" in briefing


def test_the_reads_are_granted_and_the_writes_ask():
    """Each grant names the helper by its path from the bot directory, with no
    variable: Claude Code allows a command that contains a ``$VARIABLE`` only
    through an exact-text rule, and a leading ``*`` would allow any program whose
    arguments contain the helper's path."""
    grants = _skill_grants()
    for grant in grants:
        assert grant.startswith(f"Bash({HELPER} ") and "$" not in grant, grant
    for door in READ_DOORS:
        for command in (f"{HELPER} {door}", f"{HELPER} {door} 20"):
            assert any(_grant_allows(g, command) for g in grants), command
    for door in WRITE_DOORS:
        for command in (f"{HELPER} {door}", f"{HELPER} {door} --product 1 --yes"):
            assert not any(_grant_allows(g, command) for g in grants), command


def test_every_call_the_skill_documents_is_granted_exactly_when_it_reads():
    """The SKILL.md examples are the calls a bot copies: each read among them
    runs without a prompt, and each write asks."""
    grants = _skill_grants()
    calls = [
        line.split(" #")[0].strip()
        for line in (SKILL_DIR / "SKILL.md").read_text().splitlines()
        if line.startswith(f"{HELPER} ") and "<command>" not in line
    ]
    assert len(calls) >= 8, calls
    for call in calls:
        door = call.split()[1]
        assert door in READ_DOORS + WRITE_DOORS, call
        allowed = any(_grant_allows(g, call) for g in grants)
        assert allowed == (door in READ_DOORS), call
