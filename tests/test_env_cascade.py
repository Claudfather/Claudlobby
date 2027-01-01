"""The .env tier cascade — one resolver, and proof both sides read it (#1226).

Three things are gated here, and they are not the same thing:

1. **The rewire preserved behaviour.** ``start-bot.sh`` used to hold the tier
   order inline; it now consumes ``env_tier_present_files``. The order is the
   reference implementation and must not have moved, so the pre-#1226 block is
   transcribed below and run against the new door over every presence
   combination.
2. **The cascade matches the SHELL**, not merely matches itself. The merge is
   asserted against a real ``bash`` sourcing the same files, because "most
   specific wins" is a claim about shell assignment and a Python-only assertion
   would only prove Python agrees with Python.
3. **The instrument can fail.** Each agreement test has a mutation twin that
   breaks the thing under test and requires the check to go red — a check that
   silently stops applying returns its negative verdict, which reads as a pass.
"""

from __future__ import annotations

import itertools
import shutil
import subprocess
import textwrap
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from claudlobby.env_tiers import EnvTier, ResolverUnavailable, cascade, places_kept, read_tiers
from tests.package_fixtures import source_package
from claudlobby.paths import Paths

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB = REPO_ROOT / "claudlobby/_runtime_scripts" / "lib-common.sh"
RESOLVER = REPO_ROOT / "claudlobby/_runtime_scripts" / "env-tiers.sh"
# lib-common.sh unconditionally sources supervisor.sh from its own directory
# (#1573 task 6) -- a real-content copy of lib-common.sh written into a
# throwaway estate now needs this sibling present too, exactly as it already
# needs lib-common.sh itself.
SUPERVISOR = REPO_ROOT / "claudlobby/_runtime_scripts" / "supervisor.sh"

TIERS = ("host", "root", "fleet", "bot")

# start-bot.sh moved from lib/ in #1989, and `git log -- <path>` does not follow
# a move, so the history search names both paths.
_START_BOT_PATHS = ("claudlobby/_runtime_scripts/start-bot.sh", "lib/start-bot.sh")

# The pre-#1226 inline block from claudlobby/_runtime_scripts/start-bot.sh, transcribed verbatim.
# `test_the_transcription_is_faithful` pins it against git history so this
# cannot quietly become a copy of the NEW behaviour and agree with itself.
LEGACY_BLOCK = textwrap.dedent(
    """\
    legacy_source_list() {
        [ -f "$HOME/.env" ]                                && printf '%s\\n' "$HOME/.env"
        if [ -n "${CLAUDLOBBY_ROOT:-}" ] && [ -f "$CLAUDLOBBY_ROOT/.env" ]; then
            printf '%s\\n' "$CLAUDLOBBY_ROOT/.env"
        fi
        if [ -n "${FLEET_NAME:-}" ] && [ -n "${CLAUDLOBBY_ROOT:-}" ]; then
            _sb_fleet_dir=$(resolve_fleet_dir "$FLEET_NAME") || _sb_fleet_dir="$CLAUDLOBBY_ROOT/local/$FLEET_NAME"
            local_fleet_env="$_sb_fleet_dir/.env"
            [ -f "$local_fleet_env" ] && printf '%s\\n' "$local_fleet_env"
        fi
        [ -f "$BOT_DIR/.env" ]                             && printf '%s\\n' "$BOT_DIR/.env"
        return 0
    }
    """
)

FLEET_YAML = "fleet:\n  manager: solo\n  name: {name}\n  bots:\n    solo:\n      expertise: [x]\n"


def _bash(snippet: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    full = {"PATH": "/usr/bin:/bin", **env}
    return subprocess.run(
        ["bash", "-c", f'set +e; source "{LIB}" >/dev/null 2>&1; set +e; {snippet}'],
        capture_output=True,
        text=True,
        timeout=60,
        env=full,
    )


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    """A root with one fleet and one bot, no .env files anywhere yet."""
    (tmp_path / "library").mkdir()
    (tmp_path / "lib").mkdir()
    fleet = tmp_path / "local" / "acme"
    (fleet / "runtime" / "bots" / "solo").mkdir(parents=True)
    (fleet / "fleet.yaml").write_text(FLEET_YAML.format(name="acme"))
    return tmp_path


def _tier_paths(root: Path) -> dict[str, Path]:
    return {
        "host": root / "fakehome" / ".env",
        "root": root / ".env",
        "fleet": root / "local" / "acme" / ".env",
        "bot": root / "local" / "acme" / "runtime" / "bots" / "solo" / ".env",
    }


def _env_for(root: Path) -> dict[str, str]:
    (root / "fakehome").mkdir(exist_ok=True)
    return {
        "HOME": str(root / "fakehome"),
        "CLAUDLOBBY_ROOT": str(root),
        "FLEET_NAME": "acme",
        "BOT_DIR": str(root / "local" / "acme" / "runtime" / "bots" / "solo"),
    }


# --------------------------------------------------------------------------
# 1. The rewire preserved the runtime's order
# --------------------------------------------------------------------------


@pytest.mark.parametrize("present", list(itertools.product([False, True], repeat=4)))
def test_new_door_matches_the_pre_rewire_block(estate: Path, present: tuple) -> None:
    """Every presence combination produces the identical source list.

    Sixteen cases rather than one: the tiers are guarded by four different
    conditions in the old block, so a single all-present fixture would exercise
    exactly one path through it and pass on a rewire that dropped a guard.
    """
    paths = _tier_paths(estate)
    env = _env_for(estate)
    for tier, is_present in zip(TIERS, present):
        if is_present:
            paths[tier].parent.mkdir(parents=True, exist_ok=True)
            paths[tier].write_text(f"export FROM_{tier.upper()}=1\n")

    legacy = _bash(LEGACY_BLOCK + "legacy_source_list", env)
    new = _bash('env_tier_present_files "$BOT_DIR" "$FLEET_NAME"', env)

    assert legacy.stdout == new.stdout, (
        f"presence={dict(zip(TIERS, present))}\n"
        f"legacy:\n{legacy.stdout}\nnew:\n{new.stdout}"
    )
    # Not vacuous: with anything present there must BE a source list.
    if any(present):
        assert new.stdout.strip(), "agreement on two empty outputs proves nothing"


def test_the_agreement_check_can_fail(estate: Path) -> None:
    """Positive control for the test above.

    Reverse the cascade and require disagreement. Without this, an
    ``env_tier_present_files`` that silently emitted nothing would agree with a
    legacy block that also emitted nothing, and sixteen green cases would mean
    the door was never exercised.
    """
    paths = _tier_paths(estate)
    env = _env_for(estate)
    for tier in TIERS:
        paths[tier].parent.mkdir(parents=True, exist_ok=True)
        paths[tier].write_text(f"export FROM_{tier.upper()}=1\n")

    legacy = _bash(LEGACY_BLOCK + "legacy_source_list", env)
    mutated = _bash(
        'env_tier_present_files "$BOT_DIR" "$FLEET_NAME" | tac', env
    )
    assert legacy.stdout != mutated.stdout
    assert len(legacy.stdout.strip().splitlines()) == 4


def test_the_transcription_is_faithful() -> None:
    """The legacy block above is a shape that actually shipped.

    Pinned against git rather than trusted, because a transcription that
    drifted toward the new behaviour would make the agreement test compare the
    new door with itself — green, and evidence of nothing.

    Asserts that SOME revision of start-bot.sh, at either of its paths, carried all four legacy
    lines together, rather than pinning one SHA. A single-SHA pin is only
    correct until this change lands (after which HEAD holds the new block) and
    ``git log -S`` returns the commit that INTRODUCED a string, which for these
    lines predates the nested-fleet rewrite that gave the block its final shape.

    The search begins with the OLDEST revision and stops at the block. New revisions
    come after it, so they never make the search longer, and it needs no limit.

    NEEDS HISTORY, AND "HAS HISTORY" IS NOT THE SAME QUESTION AS "HAS ENOUGH".
    The first version of this guard skipped on ``rc != 0 or not stdout`` — that
    is history ABSENT. CI clones at ``depth 1``, where ``git log`` returns ONE
    commit at rc 0: present but INSUFFICIENT. The guard read healthy, the single
    revision was HEAD carrying the NEW block, and the test failed on a branch
    that was correct. A degraded resource passes a presence check.

    So insufficiency is decided on the FAILURE path, not upfront. A shallow
    clone deep enough to contain the legacy block still proves the point, and
    skipping before looking would throw that coverage away for no gain. Only
    when the search comes back empty does it matter whether history could have
    answered: truncated -> skip (undecidable), complete -> fail (real drift).
    """
    log = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "--reverse", "--format=%H", "--", *_START_BOT_PATHS],
        capture_output=True, text=True, timeout=120,
    )
    if log.returncode != 0 or not log.stdout.strip():
        pytest.skip("git history unavailable (not a repo, or an exported tree)")
    shas = log.stdout.split()
    wanted = (
        '[ -f "$HOME/.env" ]',
        'if [ -n "${CLAUDLOBBY_ROOT:-}" ] && [ -f "$CLAUDLOBBY_ROOT/.env" ]; then',
        '_sb_fleet_dir=$(resolve_fleet_dir "$FLEET_NAME") || _sb_fleet_dir="$CLAUDLOBBY_ROOT/local/$FLEET_NAME"',
        '[ -f "$BOT_DIR/.env" ]',
    )
    for line in wanted:
        assert line in LEGACY_BLOCK, f"transcription lost: {line}"
    for sha in shas:
        for path in _START_BOT_PATHS:
            blob = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "show", f"{sha}:{path}"],
                capture_output=True, text=True, timeout=60,
            ).stdout
            if all(line in blob for line in wanted):
                return
    paths = " or ".join(_START_BOT_PATHS)
    if _history_is_truncated():
        pytest.skip(
            f"history is truncated (shallow clone; {len(shas)} revision(s) of "
            f"{paths} reachable) — cannot distinguish a drifted "
            f"transcription from a block that predates the clone depth"
        )
    pytest.fail(
        f"none of the {len(shas)} revisions touching {paths} carried "
        f"the transcribed legacy block — the transcription has drifted"
    )


def _history_is_truncated() -> bool:
    """True when this checkout cannot see all of its own history.

    Asked only after a search has already come back empty, to decide whether
    that emptiness is evidence. ``--is-shallow-repository`` prints
    ``true``/``false``; anything else (old git, not a repo) is treated as
    truncated, which fails toward SKIP rather than toward a false drift alarm.
    """
    probe = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--is-shallow-repository"],
        capture_output=True, text=True, timeout=60,
    )
    return probe.returncode != 0 or probe.stdout.strip() != "false"


# --------------------------------------------------------------------------
# 2. The cascade matches the shell
# --------------------------------------------------------------------------


def _shell_resolved(estate: Path, var: str) -> str:
    """What a real shell resolves *var* to after sourcing the present tiers."""
    env = _env_for(estate)
    out = _bash(
        'while IFS= read -r f; do . "$f"; done '
        f'< <(env_tier_present_files "$BOT_DIR" "$FLEET_NAME"); printf %s "${{{var}-<UNSET>}}"',
        env,
    )
    return out.stdout


def _python_resolved(estate: Path, var: str):
    rows = _bash('env_tier_rows "$BOT_DIR" "$FLEET_NAME"', _env_for(estate)).stdout
    tiers = [
        EnvTier(t, Path(p) if p else None, s)
        for t, p, s in (ln.split("\t") for ln in rows.splitlines() if ln.strip())
    ]
    return cascade(tiers).get(var)


def _write(estate: Path, **by_tier: str) -> None:
    paths = _tier_paths(estate)
    for tier, line in by_tier.items():
        paths[tier].parent.mkdir(parents=True, exist_ok=True)
        paths[tier].write_text(line)


def test_most_specific_assignment_wins(estate: Path) -> None:
    _write(
        estate,
        host="export TOK=from_host\n",
        root="export TOK=from_root\n",
        fleet="export TOK=from_fleet\n",
        bot="export TOK=from_bot\n",
    )
    res = _python_resolved(estate, "TOK")
    assert res.value == "from_bot"
    assert res.tier == "bot"
    assert res.assigned_by == ("host", "root", "fleet", "bot")
    assert res.shadowed == ("host", "root", "fleet")
    assert _shell_resolved(estate, "TOK") == "from_bot"


def test_an_empty_assignment_beats_a_real_value_upstream(estate: Path) -> None:
    """The live #1213 case: a tier holding "" is a WIN, not a miss.

    This is the question the cascade had to answer — an empty string is neither
    "present" nor "absent" in the way a naive check means those words. Sourcing
    is assignment, so the empty one wins and the upstream secret is gone. On
    this estate that is why GITHUB_PAT resolves to "" on two of four fleets
    while a real 40-char token sits at the same tier on the other two.
    """
    _write(estate, root="export GITHUB_PAT=realtoken40chars\n", fleet="export GITHUB_PAT=\n")
    res = _python_resolved(estate, "GITHUB_PAT")
    assert res.value == ""
    assert res.empty is True
    assert res.tier == "fleet"
    assert res.shadowed == ("root",)
    # And the shell agrees — the whole point. Set-but-empty, not unset.
    assert _shell_resolved(estate, "GITHUB_PAT") == ""


def test_a_value_downstream_of_an_empty_still_wins(estate: Path) -> None:
    """The mirror case, so 'empty wins' is not read as 'empty poisons'."""
    _write(estate, root="export GITHUB_PAT=\n", fleet="export GITHUB_PAT=realtoken\n")
    res = _python_resolved(estate, "GITHUB_PAT")
    assert res.value == "realtoken"
    assert res.tier == "fleet"
    assert _shell_resolved(estate, "GITHUB_PAT") == "realtoken"


def test_an_unmentioned_var_is_absent_not_empty(estate: Path) -> None:
    """Absent and empty must stay distinguishable — different remedies."""
    _write(estate, fleet="export OTHER=1\n")
    assert _python_resolved(estate, "GITHUB_PAT") is None
    assert _shell_resolved(estate, "GITHUB_PAT") == "<UNSET>"


# --------------------------------------------------------------------------
# 3. Row semantics, isolation, and refusal
# --------------------------------------------------------------------------


def test_all_four_tiers_are_reported_even_when_absent(estate: Path) -> None:
    rows = _bash('env_tier_rows "$BOT_DIR" "$FLEET_NAME"', _env_for(estate)).stdout
    got = [ln.split("\t") for ln in rows.splitlines()]
    assert [r[0] for r in got] == list(TIERS)
    assert all(r[2] == "absent" for r in got), got


def test_unresolved_is_not_absent(estate: Path) -> None:
    """A tier that does not APPLY is a third state, not a missing file.

    Collapsing them would make a root-mode run report a fleet .env that could
    never exist as merely 'not created yet', which sends someone to create it.
    """
    env = {**_env_for(estate), "FLEET_NAME": "", "BOT_DIR": ""}
    rows = _bash('env_tier_rows "" ""', env).stdout
    states = dict((r[0], r[2]) for r in (ln.split("\t") for ln in rows.splitlines()))
    assert states["fleet"] == "unresolved"
    assert states["bot"] == "unresolved"


def test_ambient_env_cannot_redirect_the_answer(estate: Path, monkeypatch) -> None:
    """A caller's own session must not steer the resolver.

    Every var this resolver reads is one a live bot session exports. An
    inherited environment let a previous investigation's assertion read a
    different ledger than the one under test, and it came back clean on every
    arm at once.
    """
    (estate / "local" / "acme" / ".env").write_text("export TOK=correct\n")
    decoy = estate / "decoy"
    (decoy / "runtime" / "bots" / "solo").mkdir(parents=True)
    (decoy / "runtime" / "bots" / "solo" / ".env").write_text("export TOK=wrong\n")
    monkeypatch.setenv("BOT_DIR", str(decoy / "runtime" / "bots" / "solo"))
    monkeypatch.setenv("FLEET_NAME", "not-acme")
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(decoy))

    paths = Paths(root=estate, fleet_dir=estate / "local" / "acme",
                  package=replace(source_package(), native=estate / "lib"))
    (estate / "lib" / "env-tiers.sh").write_bytes(RESOLVER.read_bytes())
    (estate / "lib" / "lib-common.sh").write_bytes(LIB.read_bytes())
    (estate / "lib" / "supervisor.sh").write_bytes(SUPERVISOR.read_bytes())
    tiers = read_tiers(paths, bot_name="solo")
    by_tier = {t.tier: t for t in tiers}
    assert by_tier["fleet"].path == estate / "local" / "acme" / ".env"
    assert by_tier["fleet"].state == "present"
    assert decoy not in by_tier["bot"].path.parents


def test_a_missing_resolver_raises_rather_than_guessing(estate: Path) -> None:
    """No fallback ordering. A fallback IS the second copy, consulted exactly
    when the two are most likely to have diverged."""
    paths = Paths(root=estate, fleet_dir=estate / "local" / "acme",
                  package=replace(source_package(), native=estate / "lib"))
    with pytest.raises(ResolverUnavailable, match="will not substitute"):
        read_tiers(paths, bot_name="solo")


# --------------------------------------------------------------------------
# 4. The tier NAME registry, and what it is allowed to mean (#1226 stage 2)
# --------------------------------------------------------------------------


def test_the_tier_registry_matches_the_resolver(estate: Path) -> None:
    """``ENV_TIERS`` names exactly the tiers the runtime emits, in its order.

    Without this pin ``ENV_TIERS`` is a second copy of the cascade wearing a
    different hat — the precise failure the resolver exists to end. It is a
    NAME registry for validating a declaration and nothing more; the order and
    the paths stay in bash.
    """
    from claudlobby.known_values import ENV_TIERS

    rows = _bash('env_tier_rows "$BOT_DIR" "$FLEET_NAME"', _env_for(estate)).stdout
    emitted = tuple(ln.split("\t")[0] for ln in rows.splitlines() if ln.strip())
    assert emitted == ENV_TIERS


def test_deprecated_tiers_are_a_subset_of_the_registry() -> None:
    """A deprecation that names a tier the registry does not have is a typo
    nothing would catch — the warning branch simply never fires."""
    from claudlobby.known_values import DEPRECATED_ENV_TIERS, ENV_TIERS

    assert DEPRECATED_ENV_TIERS <= set(ENV_TIERS)
    assert DEPRECATED_ENV_TIERS, "an empty set would make the warn branch dead"


@pytest.mark.parametrize("tier", ["host", "root", "fleet", "bot"])
def test_every_cascade_tier_is_declarable(tier: str) -> None:
    """All four, not two. ``host`` was the tier the contract could not express
    at all, despite being FIRST in the runtime chain."""
    from claudlobby.validator import _env_contract_errors

    errs = _env_contract_errors({"TOK": {"secret": True, "default_tier": tier}}, "f")
    hard = [e for e in errs if "unknown level" in e]
    assert not hard, errs


def test_an_unknown_tier_is_rejected() -> None:
    """It used to be accepted silently and bucketed as fleet.

    A typo'd tier is invisible at runtime — the var still resolves, from
    wherever a value happens to sit — so it must fail at declaration time or
    never.
    """
    from claudlobby.validator import _env_contract_errors

    errs = _env_contract_errors({"TOK": {"secret": True, "default_tier": "flete"}}, "f")
    assert any("unknown level 'flete' (`default_tier` in a fleet's own file)" in e for e in errs), errs
    assert any("fleet" in e for e in errs), "should suggest the near miss"


def test_the_deprecated_root_tier_is_reported_not_silently_accepted() -> None:
    from claudlobby.validator import _env_contract_errors

    errs = _env_contract_errors({"TOK": {"secret": True, "default_tier": "root"}}, "f")
    assert any("wound down" in e for e in errs), errs


def test_the_missing_var_warning_no_longer_names_one_tier_as_the_location() -> None:
    """The message is half the defect.

    "add to fleet-tier .env" sends an operator to one file for a var that would
    resolve from any of four, and is why a value already sitting at the host or
    bot tier still read as missing.
    """
    import claudlobby.validator as v

    src = Path(v.__file__).read_text()
    assert "add to {req.default_tier}-tier .env" not in src
    assert "add it at any tier" in src


# --------------------------------------------------------------------------
# 5. Shadowing must be visible, not merely survivable
# --------------------------------------------------------------------------


def test_an_empty_win_over_a_real_value_names_what_it_blanked(estate: Path) -> None:
    """The row worth interrupting someone over.

    A presence-only check cannot see this state: the key IS set, so nothing
    reports it missing, and a value DOES exist, so nothing reports it
    unconfigured — yet the runtime hands the integration "". It is what this
    estate enters the moment a host-tier PAT appears under the fleet .env's
    pristine composer stub.
    """
    _write(estate, host="export GITHUB_PAT=realhostvalue\n", fleet="export GITHUB_PAT=\n")
    res = _python_resolved(estate, "GITHUB_PAT")
    assert res.empty is True
    assert res.tier == "fleet"
    assert res.blanked_upstream == ("host",)
    assert _shell_resolved(estate, "GITHUB_PAT") == ""


def test_blanked_upstream_is_empty_when_nothing_was_lost(estate: Path) -> None:
    """Positive control's twin: the property must not fire on every empty.

    An empty var that was never set upstream is an unconfigured var — ordinary,
    and a remedy of "add the secret". Reporting it as blanking would bury the
    real rows in noise, which is how a true signal gets suppressed.
    """
    _write(estate, fleet="export GITHUB_PAT=\n")
    res = _python_resolved(estate, "GITHUB_PAT")
    assert res.empty is True
    assert res.blanked_upstream == ()


def test_a_real_value_downstream_reports_no_blanking(estate: Path) -> None:
    _write(estate, host="export GITHUB_PAT=\n", fleet="export GITHUB_PAT=real\n")
    res = _python_resolved(estate, "GITHUB_PAT")
    assert res.blanked_upstream == ()
    assert res.shadowed == ("host",)


def test_assignments_never_carry_the_secret_itself(estate: Path) -> None:
    """The provenance trail is (tier, has_a_value) booleans by construction.

    This record is printed by the register and passed around; a value that
    never enters the structure cannot leave it. Presence is the whole question.
    """
    _write(estate, host="export GITHUB_PAT=supersecret\n", fleet="export GITHUB_PAT=\n")
    res = _python_resolved(estate, "GITHUB_PAT")
    assert res.assignments == (("host", True), ("fleet", False))
    assert "supersecret" not in repr(res.assignments)


# --------------------------------------------------------------------------
# 6. Per-scope credential source override (#1214 F6c)
# --------------------------------------------------------------------------


def test_a_bot_override_beats_the_fleet_default() -> None:
    """"(a) should work if configured at bot, fleet, or host level."

    Merged fleet-then-bot with the bot winning — the same direction the .env
    cascade runs and the same merge git_credentials already uses, so a reader
    who learns one has learned all three.
    """
    from claudlobby.config import _parse_credential_sources

    merged = {
        **_parse_credential_sources({"GITHUB_PAT": "cli:gh-token"}, where="fleet"),
        **_parse_credential_sources({"GITHUB_PAT": "literal"}, where="bot"),
    }
    assert merged == {"GITHUB_PAT": "literal"}


def test_an_override_key_must_be_an_env_var_name() -> None:
    from claudlobby.config import _parse_credential_sources

    with pytest.raises(ValueError, match="env var NAME"):
        _parse_credential_sources({"not-a-var": "literal"}, where="t")


def test_an_override_source_is_held_to_the_same_closed_registry() -> None:
    """A laxer door into the same resolver voids the injection guarantee for
    both doors, not just the new one."""
    from claudlobby.known_values import KNOWN_CREDENTIAL_SOURCES
    import claudlobby.validator as v

    src = Path(v.__file__).read_text()
    assert "credential_sources['{var_name}']" in src
    assert "KNOWN_CREDENTIAL_SOURCES" in src
    # And the registry it is checked against is the one the contract uses.
    assert "cli:gh-token" in KNOWN_CREDENTIAL_SOURCES


def test_set_but_empty_and_absent_get_different_remedies() -> None:
    """Two states a value-based check collapses, with opposite fixes.

    Telling an operator to ADD a var that is already assigned-empty sends them
    to write it at the very tier whose empty assignment is blanking it.
    """
    import claudlobby.validator as v

    src = Path(v.__file__).read_text()
    assert "SET BUT EMPTY" in src
    assert "adding it again at the same tier changes nothing" in src
    assert "no .env tier sets it" in src


def test_the_legacy_tier_key_fails_loudly_rather_than_defaulting() -> None:
    """A renamed schema key silently defaults every unmigrated declaration.

    A fleet overlay carrying the old `tier:` would fall back to 'fleet' and
    look fine — and unlike most schema drift this one is invisible at runtime,
    because a mis-tiered var still resolves from wherever a value sits.
    """
    from claudlobby.validator import _env_contract_errors

    errs = _env_contract_errors({"TOK": {"secret": True, "tier": "bot"}}, "f")
    assert any("renamed to 'default_tier'" in e for e in errs), errs


def test_one_bad_var_does_not_smear_across_the_others() -> None:
    """The per-var label must not accumulate.

    It did: the loop rebound the file-level label, so the eighth error on a
    file read "var 'A' var 'B' ... var 'H'" and pointed the reader at seven
    vars that were fine. A message naming the wrong location is worse than a
    terse one.
    """
    from claudlobby.validator import _env_contract_errors

    errs = _env_contract_errors({"A": {}, "B": {}, "C": {}}, "integration 'x.md'")
    assert len(errs) == 3
    for var, err in zip(("A", "B", "C"), errs):
        assert err.startswith(f"integration 'x.md' var '{var}':"), err
        assert err.count("var '") == 1, err


# --------------------------------------------------------------------------
# 7. Paths.env_resolved — the READ DOOR ITSELF
# --------------------------------------------------------------------------
#
# These exist because the door shipped with ZERO consumers and ZERO tests, and
# credentials.py now depends on it. "Unwired" is a one-line fix; "unverified" is
# not, and a read path is most likely to be subtly wrong exactly where the
# estate has live evidence — empty-at-more-specific.


@pytest.fixture
def wired(tmp_path: Path, monkeypatch) -> Path:
    """A root carrying the REAL resolver, in real overlay layout."""
    (tmp_path / "library").mkdir()
    (tmp_path / "lib").mkdir()
    # supervisor.sh is a third required sibling: lib-common.sh unconditionally
    # sources it from its own directory (#1573 task 6).
    for f in ("lib-common.sh", "env-tiers.sh", "supervisor.sh"):
        (tmp_path / "lib" / f).write_bytes((REPO_ROOT / "claudlobby/_runtime_scripts" / f).read_bytes())
    fleet_dir = tmp_path / "local" / "acme"
    (fleet_dir / "runtime" / "bots" / "solo").mkdir(parents=True)
    (fleet_dir / "fleet.yaml").write_text(FLEET_YAML.format(name="acme"))
    home = tmp_path / "fakehome"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return tmp_path


def _paths(root: Path) -> Paths:
    return Paths(root=root, fleet_dir=root / "local" / "acme",
                 package=replace(source_package(), native=root / "lib"))


def test_env_resolved_reads_all_four_tiers(wired: Path) -> None:
    (wired / "fakehome" / ".env").write_text("export A=host\n")
    (wired / ".env").write_text("export B=root\n")
    (wired / "local" / "acme" / ".env").write_text("export C=fleet\n")
    (wired / "local" / "acme" / "runtime" / "bots" / "solo" / ".env").write_text(
        "export D=bot\n"
    )
    res = _paths(wired).env_resolved("solo")
    assert {k: (v.value, v.tier) for k, v in res.items() if k in "ABCD"} == {
        "A": ("host", "host"),
        "B": ("root", "root"),
        "C": ("fleet", "fleet"),
        "D": ("bot", "bot"),
    }


def test_while_places_are_kept_only_the_places_are(wired: Path) -> None:
    """A file that comes, goes or changes in the middle of a render is seen as it is then."""
    paths, bot = _paths(wired), wired / "local/acme/runtime/bots/solo/.env"
    with places_kept():
        assert "D" not in paths.env_resolved("solo")
        (wired / "lib/env-tiers.sh").write_text("exit 9\n")  # the runtime isn't asked again for the same bot
        bot.write_text("export D=bot\n")
        assert paths.env_resolved("solo")["D"].value == "bot"
        bot.write_text("export D=other\n")
        assert paths.env_resolved("solo")["D"].value == "other"
        bot.unlink()
        assert [tier.state for tier in read_tiers(paths, bot_name="solo")] == ["absent"] * 4
        with pytest.raises(ResolverUnavailable):
            read_tiers(paths)  # the team's own levels are another question
    with pytest.raises(ResolverUnavailable):
        read_tiers(paths, bot_name="solo")


@pytest.mark.parametrize("other", ["bot", "team", "folder", "root", "home", "script"])
def test_a_kept_place_answers_its_own_question_alone(wired: Path, monkeypatch, other) -> None:
    paths = _paths(wired)
    shutil.copytree(wired / "lib", wired / "lib2")
    (wired / "lib2/env-tiers.sh").write_text("printf 'host\\t/made/up/.env\\tabsent\\n'\n")
    then = {"folder": {"fleet_dir": wired / "local/second"}, "root": {"root": wired / "elsewhere"},
            "script": {"package": replace(paths.package, native=wired / "lib2")}}.get(other, {})
    with places_kept():
        first = read_tiers(paths, "solo", "acme")
        if other == "home":
            monkeypatch.setenv("HOME", str(wired))
        asks = (replace(paths, **then), "duo" if other == "bot" else "solo", "second" if other == "team" else "acme")
        started, run = [], subprocess.run
        monkeypatch.setattr(subprocess, "run", lambda *args, **how: started.append(1) or run(*args, **how))
        second = read_tiers(*asks)
        assert started == [1]
        assert (second == first) == (other == "team")  # the folder says where a team's levels are, not its name
        assert read_tiers(*asks) == second and started == [1]


def test_an_answer_that_failed_is_asked_again(wired: Path) -> None:
    script = wired / "lib/env-tiers.sh"
    works = script.read_text()
    with places_kept():
        script.write_text("exit 9\n")
        with pytest.raises(ResolverUnavailable):
            read_tiers(_paths(wired))
        script.write_text(works)
        assert len(read_tiers(_paths(wired))) == 4


def test_nothing_is_kept_after_an_end_by_an_error(wired: Path) -> None:
    script = wired / "lib/env-tiers.sh"
    with pytest.raises(RuntimeError), places_kept():
        assert read_tiers(_paths(wired))[0].path == wired / "fakehome/.env"
        raise RuntimeError
    script.write_text("printf 'host\\t/made/up/.env\\tabsent\\n'\n")
    assert read_tiers(_paths(wired))[0].path == Path("/made/up/.env")


def test_two_that_keep_places_never_share_them(wired: Path) -> None:
    """One inside the other, and one on another thread."""
    paths, script = _paths(wired), wired / "lib/env-tiers.sh"

    def elsewhere():
        with places_kept():
            return read_tiers(paths)[0].path
    with places_kept():
        first = read_tiers(paths)[0].path
        script.write_text("printf 'host\\t/made/up/.env\\tabsent\\n'\n")
        assert elsewhere() == Path("/made/up/.env")
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(elsewhere).result() == Path("/made/up/.env")
            assert pool.submit(lambda: read_tiers(paths)[0].path).result() == Path("/made/up/.env")
        assert read_tiers(paths)[0].path == first == wired / "fakehome/.env"


def test_env_resolved_honours_most_specific_wins(wired: Path) -> None:
    (wired / "fakehome" / ".env").write_text("export TOK=host\n")
    (wired / ".env").write_text("export TOK=root\n")
    (wired / "local" / "acme" / ".env").write_text("export TOK=fleet\n")
    res = _paths(wired).env_resolved("solo")
    assert res["TOK"].value == "fleet"
    assert res["TOK"].tier == "fleet"
    assert res["TOK"].shadowed == ("host", "root")


def test_env_resolved_reports_the_empty_win_as_documented(wired: Path) -> None:
    """The case the estate is live evidence for, and where a read path is most
    likely to be subtly wrong: an empty assignment at a more specific tier WINS
    and the docstring says the door reports it as such."""
    (wired / "fakehome" / ".env").write_text("export GITHUB_PAT=real_host_pat\n")
    (wired / "local" / "acme" / ".env").write_text("export GITHUB_PAT=\n")
    res = _paths(wired).env_resolved("solo")
    got = res["GITHUB_PAT"]
    assert got.value == ""
    assert got.empty is True
    assert got.tier == "fleet"
    assert got.blanked_upstream == ("host",)


def test_env_resolved_without_a_bot_omits_the_bot_tier(wired: Path) -> None:
    """Not the same as a bot whose .env is empty — the question was narrower."""
    (wired / "local" / "acme" / "runtime" / "bots" / "solo" / ".env").write_text(
        "export ONLY_AT_BOT=1\n"
    )
    assert "ONLY_AT_BOT" not in _paths(wired).env_resolved()
    assert "ONLY_AT_BOT" in _paths(wired).env_resolved("solo")


def test_env_resolved_is_wired_to_the_shipped_credential_reader() -> None:
    """A read door with no consumer is a door that certifies nothing.

    This shipped with exactly ONE caller — the #1226 canary itself — which is
    strictly worse than none: the harness made the new door look verified while
    `credentials.py` kept reading through the WRITE path, and the canary read
    clean because it was testing what the same change had just built.
    """
    import claudlobby.credentials as creds

    src = Path(creds.__file__).read_text()
    assert "env_resolved" in src, (
        "credentials.py must read the cascade, not Paths.env_file — a tool that "
        "enumerates fewer tiers than the runtime calls a host-tier credential "
        "missing, which is the #1226 defect surviving inside its own fix"
    )
