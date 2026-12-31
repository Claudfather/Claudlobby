"""#1663 — a validate run whose warnings a reader can act on.

Four properties, each pinned here: a finding with ONE cause is one line however
many bots it reaches (the fold); every warning carries a category slug passed at
the site that raises it; doctor's ``fleet-yaml`` rung names those categories
instead of a bare count; and ``config validate --warn-baseline`` fails only on a
category that is new or has grown, so a fleet with accepted warnings still has a
gate. ``--strict`` is untouched and checked here too.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from claudlobby import validator as validator_module
from claudlobby.__main__ import main
from claudlobby.config import GithubAppConfig, load_fleet
from claudlobby.doctor import DoctorReport, check_fleet_validation
from tests.package_fixtures import source_package
from claudlobby.paths import Paths
from claudlobby.validator import (
    UNCATEGORIZED,
    WARNING_CATEGORIES,
    ValidationReport,
    render_warnings,
    validate,
    warning_summary,
)

WORKERS = ["w2", "w3", "w4", "w5"]


def _paths(root: Path) -> Paths:
    return Paths(root=root, fleet_dir=None, package=source_package())


def _env(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "ghp_test")
    monkeypatch.setenv("TELEGRAM_TOKEN_LEAD", "123:abc")
    monkeypatch.setenv("TELEGRAM_TOKEN_WORKER1", "456:def")


def _grow(fleet_dir: Path, defaults: str = "", bots: dict[str, str] | None = None) -> None:
    """The shared fixture's two bots plus four plain workers: six bots, more
    than a folded line names, so a fold and its absence cannot look alike.
    ``defaults`` lands under ``fleet.defaults``; ``bots`` adds lines to one
    bot's own stanza."""
    path = fleet_dir / "fleet.yaml"
    text = path.read_text()
    anchor = "    protocols: [report-back]\n"
    assert text.count(anchor) == 1, "the fixture's defaults block moved"
    text = text.replace(anchor, anchor + defaults)
    for name in WORKERS:
        text += f"    {name}:\n      expertise: [software-engineering]\n"
        text += (bots or {}).get(name, "")
    path.write_text(text)


def _validate(fleet_dir: Path):
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    return validate(fleet, _paths(fleet_dir))


def _of(report: ValidationReport, kind: str) -> list[str]:
    return [m for k, m in report.categorized() if k == kind]


# ── the fold ────────────────────────────────────────────────────────────────


class TestSharedCauseIsOneLine:
    def test_a_fleet_level_retired_key_warns_once_and_names_the_bot_count(
        self, fleet_dir, monkeypatch
    ):
        _env(monkeypatch)
        _grow(fleet_dir, defaults="    observability:\n      reap_days: 30\n")
        report = _validate(fleet_dir)
        hits = [w for w in report.warnings if "reap_days" in w]
        assert len(hits) == 1, hits  # one key in one block: one line, not six
        assert hits[0].startswith("defaults.observability.reap_days has no reader")
        assert hits[0].endswith("affects 6 bot(s): lead, worker-1, w2, w3 (+2 more)")
        assert report.warning_categories["retired-key"] == 1

    def test_a_voice_at_the_old_path_is_one_line_per_file_until_it_moves(
        self, fleet_dir, monkeypatch
    ):
        """#2150: the old overlay voices/ still composes for one release, and
        validate names each file there once, however many bots declare it."""
        _env(monkeypatch)
        _grow(fleet_dir, bots={"w2": "      voice: voices/old-one.md\n",
                               "w3": "      voice: voices/old-one.md\n",
                               "w4": "      voice: voices/moved.md\n"})
        paths = _paths(fleet_dir)
        paths.legacy_overlay_voices.mkdir(exist_ok=True)
        old = paths.legacy_overlay_voices / "old-one.md"
        old.write_text("---\nname: Old\n---\n\nOld.\n")
        paths.overlay_voices.mkdir(parents=True, exist_ok=True)
        (paths.overlay_voices / "moved.md").write_text("---\nname: Moved\n---\n\nMoved.\n")
        report = _validate(fleet_dir)
        assert _of(report, "voice-legacy-path") == [
            f"voice file {old} is at the old voices/ path; move it to "
            f"{paths.overlay_voices}/ — affects 2 bot(s): w2, w3"
        ]
        assert _of(report, "voice-missing") == []
        old.rename(paths.overlay_voices / "old-one.md")
        report = _validate(fleet_dir)
        assert _of(report, "voice-legacy-path") == [] and _of(report, "voice-missing") == []

    def test_a_mount_that_is_left_out_is_named_with_its_bots(self, fleet_dir, monkeypatch, tmp_path):
        """Its bots start without the folder, and nothing else says so."""
        _env(monkeypatch)
        home = tmp_path / "somebody"
        (home / "notes").mkdir(parents=True)
        (home / "circle").symlink_to(home / "circle")
        monkeypatch.setenv("HOME", str(home))
        _grow(fleet_dir, defaults="    mounts: {disk: /}\n",
              bots={"w2": "      mounts: {notes: ~/notes, 7: ~/notes, empty: , circle: ~/circle, theirs: ~no-such-account/x}\n"})
        circle, disk, empty, theirs = sorted(_of(_validate(fleet_dir), "mount-left-out"))
        assert circle.startswith("there is no folder at mount 'circle' (~/circle): ") and circle.endswith("1 bot(s): w2")
        assert "mount 'empty' (None)" in empty
        assert "~no-such-account/x" in theirs and theirs.endswith("1 bot(s): w2")
        assert "mount 'disk' (/): it leads out of the home folder" in disk and "affects 6 bot(s)" in disk

    def test_a_retired_key_in_one_bots_own_stanza_stays_that_bots(
        self, fleet_dir, monkeypatch
    ):
        _env(monkeypatch)
        _grow(fleet_dir, bots={"w3": "      observability:\n        reap_days: 30\n"})
        hits = [w for w in _validate(fleet_dir).warnings if "reap_days" in w]
        assert hits == [
            "bot 'w3': observability.reap_days has no reader since the F18 closure"
            f" — remove it ({validator_module._RETIRED_OBSERVABILITY_KEYS['reap_days']})"
        ]

    def test_a_defaults_level_runtime_key_warns_once_naming_agent_cli(self, fleet_dir, monkeypatch):
        """#2145 Q1: `runtime:` is the draft spelling of `agent_cli:` and nothing
        reads it. An unknown bot key is otherwise ignored; this one is said."""
        _env(monkeypatch)
        _grow(fleet_dir, defaults="    runtime: claude\n")
        report = _validate(fleet_dir)
        hits = _of(report, "retired-key")
        assert hits == ["defaults.runtime has no reader — the key is agent_cli: (#2145); rename or remove it"
                        " — affects 6 bot(s): lead, worker-1, w2, w3 (+2 more)"], report.categorized()
        assert not report.has_errors, report.errors

    def test_a_runtime_key_in_one_bots_own_stanza_stays_that_bots(self, fleet_dir, monkeypatch):
        _env(monkeypatch)
        _grow(fleet_dir, bots={"w3": "      runtime: claude\n"})
        report = _validate(fleet_dir)
        assert _of(report, "retired-key") == [
            "bot 'w3': runtime has no reader — the key is agent_cli: (#2145); rename or remove it"]
        assert not report.has_errors, report.errors

    def test_the_retired_direct_launch_key_loads_and_is_said_to_do_nothing(self, fleet_dir, monkeypatch):
        """#3399, 1d: every bot starts its npx servers from the pinned copy, so
        `mcp_direct_launch` has no job. An old fleet.yaml still loads, and the
        key is named with what replaced it rather than ignored."""
        _env(monkeypatch)
        _grow(fleet_dir, bots={"w3": "      mcp_direct_launch: true\n"})
        report = _validate(fleet_dir)
        [hit] = _of(report, "retired-key")
        assert hit.startswith("bot 'w3': mcp_direct_launch does nothing: every bot's local servers"
                              " start through the connector launcher"), hit
        assert hit.endswith("; remove it"), hit
        assert not report.has_errors, report.errors

    def test_the_retired_direct_launch_key_in_defaults_warns_once(self, fleet_dir, monkeypatch):
        _env(monkeypatch)
        _grow(fleet_dir, defaults="    mcp_direct_launch: true\n")
        report = _validate(fleet_dir)
        [hit] = _of(report, "retired-key")
        assert hit.startswith("defaults.mcp_direct_launch does nothing:"), hit
        assert "affects 6 bot(s)" in hit, hit
        assert not report.has_errors, report.errors

    def test_an_env_var_set_empty_above_the_bot_tier_warns_once_and_a_bot_tier_one_stays_its_own(
        self, fleet_dir, monkeypatch
    ):
        _env(monkeypatch)
        monkeypatch.delenv("GITHUB_PAT", raising=False)
        _grow(fleet_dir, defaults="    connectors: [github]\n")
        (fleet_dir / ".env").write_text("GITHUB_PAT=\n")
        own_env = _paths(fleet_dir).bot_runtime("w4") / ".env"
        own_env.parent.mkdir(parents=True, exist_ok=True)
        own_env.write_text("GITHUB_PAT=\n")
        # The fixture declares GITHUB_PAT on two surfaces (the MCP fragment and
        # the integration doc) and each surface warns; this is about the MCP one.
        hits = [w for w in _of(_validate(fleet_dir), "env-empty") if "mcp/github" in w]
        # Two causes, two lines: the fleet-tier stub reaching five bots, and
        # w4's own stub, which fixing the fleet tier would leave in place.
        assert len(hits) == 2, hits
        assert hits[0].startswith("bot 'w4': mcp/github requires GITHUB_PAT but it is SET BUT EMPTY")
        assert hits[1].startswith("mcp/github requires GITHUB_PAT but it is SET BUT EMPTY")
        assert hits[1].endswith("affects 5 bot(s): lead, worker-1, w2, w3 (+1 more)")

    def test_an_env_var_no_tier_sets_warns_once(self, fleet_dir, monkeypatch):
        _env(monkeypatch)
        monkeypatch.delenv("GITHUB_PAT", raising=False)
        _grow(fleet_dir, defaults="    connectors: [github]\n")
        hits = [w for w in _validate(fleet_dir).warnings if "mcp/github requires GITHUB_PAT" in w]
        assert len(hits) == 1, hits
        assert "no .env tier sets it" in hits[0]
        assert hits[0].endswith("affects 6 bot(s): lead, worker-1, w2, w3 (+2 more)")

    def test_the_claudron_host_facts_warn_once_for_every_vault_wired_bot(
        self, fleet_dir, tmp_path, monkeypatch
    ):
        _env(monkeypatch)
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        missing = tmp_path / "no-vault-here"
        _grow(fleet_dir, defaults=f"    claudron_vault_path: {missing}\n")
        report = _validate(fleet_dir)
        for kind, text in (
            ("claudron-path", "claudron CLI is not on PATH"),
            ("vault-path", "is not a directory on this host"),
        ):
            hits = _of(report, kind)
            assert len(hits) == 1, (kind, hits)
            assert text in hits[0] and "affects 6 bot(s)" in hits[0], hits[0]

    def test_the_operator_gitconfig_gaps_warn_once(self, fleet_dir, tmp_path, monkeypatch):
        import claudlobby.composer as comp

        _env(monkeypatch)
        _grow(fleet_dir)
        op = tmp_path / "op.gitconfig"  # no identity, and an ssh-forcing rewrite
        op.write_text('[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n')
        monkeypatch.setattr(comp, "_operator_gitconfig", lambda: op)
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        for name in ("lead", "worker-1", "w2"):
            fleet.bots[name].git_credentials = {"OrgA": "ORG_A_PAT"}
        for name in ("w3", "w4"):
            fleet.bots[name].github_app = GithubAppConfig()
        report = validate(fleet, _paths(fleet_dir))
        identity = _of(report, "git-identity")
        # One host file, two consumers: the credential include (three bots)
        # and the App's identity fallback (two) — two findings, not five.
        assert len(identity) == 2, identity
        assert identity[0].endswith("affects 3 bot(s): lead, worker-1, w2")
        assert identity[1].endswith("affects 2 bot(s): w3, w4")
        rewrite = _of(report, "git-rewrite")
        assert len(rewrite) == 1 and rewrite[0].endswith("affects 2 bot(s): w3, w4"), rewrite


# ── a fleet's own copy of a shared skill ────────────────────────────────────

SHARED_LISTS = {
    "tool_grants": ["Bash(probe.sh list *)", "Bash(probe.sh read *)"],
    "ask_grants": ["Bash(probe.sh send *)"],
    "deny_grants": ["Bash(curl *probe.test*)"],
}


def _skill(folder: Path, lists: dict) -> None:
    folder.mkdir(parents=True)
    head = yaml.safe_dump({"name": folder.name, "description": "made up", **lists})
    (folder / "SKILL.md").write_text(f"---\n{head}---\n\n# Probe\n")


def _with_a_shared_skill(root: Path, library: Path) -> Paths:
    """The package's library with one made-up skill more, ``group/probe``."""
    shipped = source_package().library
    (library / "skills").mkdir(parents=True)
    for item in [*shipped.iterdir(), *(shipped / "skills").iterdir()]:
        if item != shipped / "skills":
            (library / item.relative_to(shipped)).symlink_to(item)
    _skill(library / "skills/group/probe", SHARED_LISTS)
    return Paths(root=root, fleet_dir=None, package=replace(source_package(), library=library))


@pytest.mark.parametrize("copy, lacks", [
    pytest.param({}, "2 of its tool_grants and 1 of its ask_grants and 1 of its deny_grants", id="no-list"),
    pytest.param({"tool_grants": SHARED_LISTS["tool_grants"][:1]}, "1 of its tool_grants", id="one-grant-short"),
    pytest.param({"deny_grants": ["Bash(wget *)"]}, "1 of its deny_grants", id="another-rule"),
    pytest.param({"tool_grants": [*SHARED_LISTS["tool_grants"], "Read"]}, None, id="one-grant-more"),
    pytest.param({"deny_grants": "Bash(curl *probe.test*)"}, None, id="a-list-that-does-not-read"),
])
def test_a_fleets_copy_of_a_shared_skill_names_what_it_drops(fleet_dir, tmp_path, monkeypatch, copy, lacks):
    """#2686. The copy replaces the shared skill whole, so what it does not repeat
    reaches no bot. One copy is one line, however its bots name the skill. A skill
    of the fleet's own and a copy that only adds are silent, and a list that does
    not read is an error already."""
    _env(monkeypatch)
    paths = _with_a_shared_skill(fleet_dir, tmp_path / "package-library")
    own = paths.overlay_library / "skills"
    _skill(own / "group/probe", {**SHARED_LISTS, **copy} if copy else {})
    _skill(own / "mine", {})
    _grow(fleet_dir, bots={"w2": "      skills: [group/probe, mine]\n", "w3": "      skills: [group/]\n"})
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    hits = _of(validate(fleet, paths), "skill-grants")
    if lacks is None:
        assert hits == []
    else:
        assert len(hits) == 1, hits
        assert hits[0].startswith(f"skill 'probe': the fleet's own copy at {own / 'group/probe'} replaces"), hits[0]
        assert f"lacks {lacks} — " in hits[0] and hits[0].endswith("affects 2 bot(s): w2, w3"), hits[0]


# ── categories ──────────────────────────────────────────────────────────────


def test_every_warning_has_a_category_and_the_counts_sum(fleet_dir, monkeypatch):
    """Positive control first: the fixture must actually raise the families it
    is built to raise, or an all-categorized result says nothing."""
    _env(monkeypatch)
    monkeypatch.delenv("GITHUB_PAT", raising=False)
    monkeypatch.delenv("TELEGRAM_TOKEN_WORKER1", raising=False)
    _grow(
        fleet_dir,
        defaults="    connectors: [github]\n    observability:\n      reap_days: 30\n",
        bots={
            "w2": "      voice: no-such-voice\n      skills: [no-such-skill]\n",
            "w3": "      guardrails: [no-such-guardrail]\n      connectors: [no-such-connector]\n",
            "w4": "      model: gpt-banana\n      reports_to: nobody\n      runtime: claude\n",
            "w5": "      observability:\n        pulse_interval: 0\n"
                  '      hooks:\n        PreToolUse:\n          - command: "$CLAUDLOBBY_ROOT/lib/bot-vitals.sh"\n',
        },
    )
    report = _validate(fleet_dir)
    raised = set(report.warning_categories)
    assert {
        "voice-missing", "skill-missing", "guardrail-missing", "connector-missing",
        "model-unknown", "topology", "obs-range", "retired-key", "env-unset", "hook-retired-path",
    } <= raised, report.categorized()
    assert UNCATEGORIZED not in raised, report.categorized()
    assert raised <= set(WARNING_CATEGORIES), raised - set(WARNING_CATEGORIES)
    assert sum(report.warning_categories.values()) == len(report.warnings)


def test_every_slug_the_validator_passes_is_registered_and_every_registered_one_is_used():
    """Static, so it covers sites no fixture reaches: an unregistered slug is a
    typo the baseline gate would report as a new category forever, and a
    registered one nothing passes is documentation of a warning that no longer
    exists. And no site may bypass ``warn`` — a direct append has no category."""
    src = Path(validator_module.__file__).read_text()
    used = set(re.findall(r'(?:report\.warn|shared\.add)\(\s*"([a-z-]+)"', src))
    used |= set(re.findall(r'\benv_kind = "([a-z-]+)"', src))
    used |= set(re.findall(r'_mp\.[A-Z]+: "([a-z-]+)"', src))
    used |= set(validator_module._REF_MISSING.values())
    assert used - set(WARNING_CATEGORIES) == set(), "unregistered slug(s)"
    assert set(WARNING_CATEGORIES) - used == set(), "registered but never raised"
    assert src.count(".warnings.append(") == 1, "only warn() itself may append"
    assert ".warnings.extend(" not in src


def test_a_direct_append_reads_uncategorized_and_shifts_nothing():
    report = ValidationReport()
    report.warn("topology", "a")
    report.warnings.append("b")  # a caller that bypassed warn()
    report.warn("dead-flag", "c")
    assert report.categorized() == [
        ("topology", "a"), (UNCATEGORIZED, "b"), ("dead-flag", "c"),
    ]
    assert sum(report.warning_categories.values()) == len(report.warnings)


# ── a warning without its text (#2153) ──────────────────────────────────────


def _rows(report: ValidationReport) -> list[dict]:
    rows = report.without_text("example")
    assert [row["category"] for row in rows] == [kind for kind, _ in report.categorized()]
    assert all(row["team"] == "example" and row["meaning"] for row in rows)
    return rows


def test_a_warning_without_its_text_names_its_bots_and_a_credentials_variable(fleet_dir, monkeypatch):
    """Each bot's own warning names that bot, a folded one every bot it reaches, and the team's own none."""
    _env(monkeypatch)
    monkeypatch.delenv("TELEGRAM_TOKEN_LEAD")
    _grow(fleet_dir, defaults="    observability:\n      reap_days: 30\n",
          bots={"w3": "      reports_to: nobody\n      model: made-up\n"})
    (fleet_dir / ".env").write_text("PLANE_SHADOW_ENABLED=1\n")
    report = _validate(fleet_dir)
    said = {(row["category"], tuple(row["bots"]), row["key"]) for row in _rows(report)}
    assert {("env-unset", ("lead",), "TELEGRAM_TOKEN_LEAD"), ("dead-flag", (), "PLANE_SHADOW_ENABLED"),
            ("topology", ("w3",), None), ("model-unknown", ("w3",), None),
            ("retired-key", ("lead", "worker-1", *WORKERS), None)} <= said
    for row, text in zip(_rows(report), report.warnings):
        if named := re.match(r"bot '([^']+)'", text):
            assert row["bots"] == [named[1]], text


@pytest.mark.parametrize("name, shown", [
    ("GITHUB_PAT", True), ("A_1", True), ("TELEGRAM_BOT_TOKEN_LEAD_2", True),
    ("TOKEN", False), ("made_up_token_0123456789", False), ("GITHUB_PAT_x", False), ("1_A", False), ("", False),
    ("GITHUB_PAT\n", False), ("A B_C", False), (None, False)])
def test_only_what_looks_like_a_variables_name_is_kept_as_one(name, shown):
    """A person writes the name into a file, and can paste the token itself there."""
    report = ValidationReport()
    report.warn("env-unset", f"bot 'lead': {name} is not set", bots=["lead"], key=name)
    [row] = _rows(report)
    assert row == {"category": "env-unset", "meaning": WARNING_CATEGORIES["env-unset"], "team": "example",
                   "bots": ["lead"], "key": name if shown else None}


def test_a_direct_append_has_a_meaning_and_no_bot():
    report = ValidationReport()
    report.warnings.append("appended by hand")
    report.warn("obs-range", "second", bots=["lead"])
    assert [(row["category"], row["bots"]) for row in _rows(report)] == [(UNCATEGORIZED, []), ("obs-range", ["lead"])]


def test_every_warning_about_an_unset_variable_or_a_flag_passes_its_name():
    """Without it, two missing tokens of one bot would read as one cause."""
    named = {"env-unset", "env-empty", "dead-flag", "credential-reserved"}
    calls = [node for node in ast.walk(ast.parse(Path(validator_module.__file__).read_text()))
             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("warn", "add") and node.args]
    about = [node for node in calls if getattr(node.args[0], "value", None) in named
             or getattr(node.args[0], "id", "") == "env_kind"]
    assert len(about) >= 9 and [node.lineno for node in about if "key" not in {k.arg for k in node.keywords}] == []


def test_the_summary_leads_with_the_largest_category_and_states_its_cap():
    report = ValidationReport()
    for kind, n in [
        ("topology", 1), ("env-empty", 3), ("dead-flag", 2), ("grant-broad", 3),
        ("skill-missing", 1), ("unknown-key", 1), ("obs-range", 1),
    ]:
        for i in range(n):
            report.warn(kind, f"{kind} {i}")
    assert warning_summary(report) == (
        "12 warning(s): env-empty×3, grant-broad×3, dead-flag×2, obs-range×1,"
        " skill-missing×1, and 2 more categories"
    )
    report.warn("repo-format", "x")
    assert warning_summary(report, top=7).endswith("topology×1, and 1 more category")


def test_validate_prints_each_warning_under_its_category():
    report = ValidationReport()
    report.warn("topology", "bot 'a': reports_to 'b' not found in fleet.bots")
    assert render_warnings(report) == [
        "[topology] bot 'a': reports_to 'b' not found in fleet.bots"
    ]


def test_fleet_yaml_rung_names_warning_categories(fleet_dir, monkeypatch):
    _env(monkeypatch)
    _grow(fleet_dir, defaults="    observability:\n      reap_days: 30\n")
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    report = DoctorReport()
    check_fleet_validation(fleet, _paths(fleet_dir), report)
    rung = next(c for c in report.checks if c.name == "fleet-yaml")
    assert rung.status == "warn"
    assert re.search(r"\b[a-z]+(?:-[a-z]+)*×\d+", rung.detail), rung.detail
    assert rung.detail.startswith(warning_summary(validate(fleet, _paths(fleet_dir))))


# ── the baseline gate ───────────────────────────────────────────────────────


def _public_rc(root: Path, *, warn_baseline: str | None = None,
               write: bool = False, strict: bool = False) -> int:
    argv = ["--root", str(root), "--json", "config", "validate"]
    if warn_baseline:
        argv.extend(("--warn-baseline", warn_baseline))
    if write:
        argv.append("--write")
    if strict:
        argv.append("--strict")
    return main(argv)


def _red_fleet(fleet_dir: Path, monkeypatch) -> None:
    """A fleet with accepted warnings (a retired key, two unset tokens), so
    ``--strict`` can never pass on it."""
    _env(monkeypatch)
    monkeypatch.delenv("TELEGRAM_TOKEN_LEAD", raising=False)
    monkeypatch.delenv("TELEGRAM_TOKEN_WORKER1", raising=False)
    _grow(fleet_dir, defaults="    observability:\n      reap_days: 30\n")


class TestWarnBaseline:
    def test_public_validate_uses_generated_fleet_context_without_a_flag(
        self, fleet_dir, monkeypatch, capsys
    ):
        overlay = fleet_dir / "local" / "test-fleet"
        overlay.mkdir(parents=True)
        (fleet_dir / "fleet.yaml").rename(overlay / "fleet.yaml")
        monkeypatch.setenv("CLAUDLOBBY_ROOT", str(fleet_dir))
        monkeypatch.setenv("FLEET_NAME", "test-fleet")
        monkeypatch.setenv("FLEET_ROOT", str(overlay))

        rc = main(["--json", "config", "validate"])
        result = json.loads(capsys.readouterr().out)
        assert rc == 0 and result["ok"] is True, result
        assert result["command"] == "config.validate"
        assert result["data"]["fleet"] == "test-fleet"

        # An explicit selector still wins over generated session context.
        rc = main(["--fleet", "missing", "--json", "config", "validate"])
        result = json.loads(capsys.readouterr().out)
        assert rc == 3 and result["error"]["code"] == "not_found"

    def test_public_config_validate_keeps_strict_and_baseline_gates(self, fleet_dir, tmp_path, monkeypatch, capsys):
        _red_fleet(fleet_dir, monkeypatch)
        base = tmp_path / "baseline.json"

        def call(*options):
            rc = main(["--root", str(fleet_dir), "--json", "config", "validate", *options])
            return rc, json.loads(capsys.readouterr().out)

        rc, written = call("--warn-baseline", str(base), "--write")
        assert rc == 0 and written["command"] == "config.validate"
        assert written["data"]["baseline_written"] is True
        assert written["data"]["warning_categories"] == json.loads(base.read_text())
        rc, accepted = call("--warn-baseline", str(base))
        assert rc == 0 and accepted["ok"] is True and accepted["data"]["warning_count"] > 0
        counts = json.loads(base.read_text())
        grown = next(kind for kind, count in counts.items() if count > 0)
        base.write_text(json.dumps({**counts, grown: counts[grown] - 1}))
        rc, rejected = call("--warn-baseline", str(base))
        assert rc == 4 and rejected["error"]["code"] == "conflict"
        rc, strict = call("--strict", "--warn-baseline", str(base))
        assert rc == 4 and strict["error"]["code"] == "conflict"
        rc, missing = call("--warn-baseline", str(tmp_path / "missing.json"))
        assert rc == 6 and missing["error"]["code"] == "unavailable"
        rc, invalid = call("--write")
        assert rc == 2 and invalid["error"]["code"] == "invalid_argument"

    def test_warn_baseline_passes_on_an_unchanged_red_baseline(self, fleet_dir, tmp_path, monkeypatch):
        _red_fleet(fleet_dir, monkeypatch)
        base = tmp_path / "baseline.json"
        assert _public_rc(fleet_dir, warn_baseline=str(base), write=True) == 0
        recorded = json.loads(base.read_text())
        assert recorded.get("retired-key") == 1 and recorded.get("env-unset") == 2, recorded
        assert _public_rc(fleet_dir, warn_baseline=str(base)) == 0

    def test_warn_baseline_fails_on_a_new_category_only(self, fleet_dir, tmp_path, monkeypatch, caplog, capsys):
        _red_fleet(fleet_dir, monkeypatch)
        base = tmp_path / "baseline.json"
        assert _public_rc(fleet_dir, warn_baseline=str(base), write=True) == 0
        capsys.readouterr()
        path = fleet_dir / "fleet.yaml"
        path.write_text(path.read_text() + "      skills: [no-such-skill]\n")  # onto w5
        with caplog.at_level(logging.INFO, logger="claudlobby"):
            assert _public_rc(fleet_dir, warn_baseline=str(base)) == 4
        assert "new warning category: skill-missing (0 → 1)" in caplog.text
        result = json.loads(capsys.readouterr().out)
        assert any("[skill-missing] bot 'w5'" in line for line in result["data"]["warnings"])

    def test_a_grown_category_fails_and_a_shrunk_one_does_not(self, fleet_dir, tmp_path, monkeypatch, caplog):
        _red_fleet(fleet_dir, monkeypatch)
        base = tmp_path / "baseline.json"
        assert _public_rc(fleet_dir, warn_baseline=str(base), write=True) == 0
        counts = json.loads(base.read_text())
        base.write_text(json.dumps({**counts, "retired-key": 3, "topology": 2}))
        assert _public_rc(fleet_dir, warn_baseline=str(base)) == 0
        base.write_text(json.dumps({**counts, "env-unset": 1}))
        with caplog.at_level(logging.INFO, logger="claudlobby"):
            assert _public_rc(fleet_dir, warn_baseline=str(base)) == 4
        assert "warning category grew: env-unset (1 → 2)" in caplog.text

    def test_a_baseline_that_cannot_be_read_refuses_rather_than_passing(self, fleet_dir, tmp_path, monkeypatch):
        _red_fleet(fleet_dir, monkeypatch)
        base = tmp_path / "baseline.json"
        assert _public_rc(fleet_dir, warn_baseline=str(base)) == 6  # absent
        for bad in ("{not json", "[1, 2]", '{"topology": -1}', '{"topology": true}'):
            base.write_text(bad)
            assert _public_rc(fleet_dir, warn_baseline=str(base)) == 6, bad

    @pytest.mark.parametrize("write", [True, False])
    def test_a_check_that_ended_early_leaves_the_baseline_alone(
        self, fleet_dir, tmp_path, monkeypatch, caplog, capsys, write
    ):
        _red_fleet(fleet_dir, monkeypatch)
        base, other = tmp_path / "baseline.json", tmp_path / "other.json"
        assert _public_rc(fleet_dir, warn_baseline=str(base), write=True) == 0
        recorded = base.read_text()
        path = fleet_dir / "fleet.yaml"
        path.write_text(path.read_text() + "      env: {K: 5}\n")  # onto w5
        for file in (base, other):
            capsys.readouterr()
            caplog.clear()
            with caplog.at_level(logging.INFO, logger="claudlobby"):
                assert _public_rc(fleet_dir, warn_baseline=str(file), write=write) == 4
            result = json.loads(capsys.readouterr().out)
            assert result["data"]["error_count"] == 1 and result["data"]["baseline_written"] is False
            assert [one.getMessage() for one in caplog.records if "baseline" in one.getMessage()] == [
                f"warning baseline {file} was not {'written' if write else 'compared'}: "
                "the check ended at an error, before it looked for warnings"]
        assert base.read_text() == recorded and not other.exists()

    def test_write_without_a_baseline_file_is_refused(self, fleet_dir, monkeypatch):
        _red_fleet(fleet_dir, monkeypatch)
        assert _public_rc(fleet_dir, write=True) == 2

    def test_strict_still_fails_on_any_warning_whatever_the_baseline_says(self, fleet_dir, tmp_path, monkeypatch):
        _red_fleet(fleet_dir, monkeypatch)
        base = tmp_path / "baseline.json"
        assert _public_rc(fleet_dir, warn_baseline=str(base), write=True) == 0
        assert _public_rc(fleet_dir, warn_baseline=str(base), strict=True) == 4
        assert _public_rc(fleet_dir, strict=True) == 4


class TestClaudnaWarnings:
    def test_harvest_pin_is_satisfied(self, fleet_dir, monkeypatch):
        _env(monkeypatch)
        _grow(fleet_dir, defaults="    claudna: {harvest: true}\n")
        assert not _of(_validate(fleet_dir), "claudna-harvest-pin")
        assert "claudna-harvest-pin" not in WARNING_CATEGORIES

    def test_tier_override_warns_without_reading_operator_environment(
        self, fleet_dir, monkeypatch
    ):
        _env(monkeypatch)
        monkeypatch.setenv("CLAUDNA_SESSION_SUMMARY", "1")
        assert not _of(_validate(fleet_dir), "claudna-env")
        (fleet_dir / ".env").write_text("CLAUDNA_SESSION_SUMMARY=1\n")
        report = _validate(fleet_dir)
        rows = _of(report, "claudna-env")
        assert len(rows) == 1 and "fleet tier" in rows[0] and "claudna:" in rows[0]
        assert not any("CLAUDNA_SESSION_SUMMARY" in e for e in report.errors)

    @pytest.mark.parametrize("claudna,said", [
        ("", "reaches the bot, as claudna.harvest is unset"),
        ("    claudna: {harvest: false}\n", "is overridden by bot.conf"),
    ])
    def test_a_tier_harvest_value_is_overridden_only_when_harvest_is_set(
        self, fleet_dir, monkeypatch, claudna, said
    ):
        _env(monkeypatch)
        if claudna:
            _grow(fleet_dir, defaults=claudna)
        (fleet_dir / ".env").write_text("CLAUDNA_HARVEST=1\n")
        rows = _of(_validate(fleet_dir), "claudna-env")
        assert len(rows) == 1 and said in rows[0]

    def test_bot_env_override_names_the_bot(self, fleet_dir, monkeypatch):
        _env(monkeypatch)
        p = fleet_dir / "fleet.yaml"
        p.write_text(
            p.read_text().replace(
                "    lead:", "    lead:\n      env: {CLAUDNA_HARVEST: '1'}"
            )
        )
        report = _validate(fleet_dir)
        rows = _of(report, "claudna-env")
        assert (
            len(rows) == 1
            and "lead" in rows[0]
            and "env:" in rows[0]
            and "claudna:" in rows[0]
        )


class TestClaudronMigrationWarningFold:
    def test_each_vault_cause_is_one_named_warning(self, fleet_dir, tmp_path, monkeypatch):
        from claudlobby import claudron_compat as compat
        _env(monkeypatch)
        vault = tmp_path / "vault"
        (vault / "_shared").mkdir(parents=True)
        _grow(fleet_dir, defaults=f"    claudron_vault_path: {vault}\n")
        original_which = validator_module.shutil.which
        monkeypatch.setattr(validator_module.shutil, "which", lambda exe: "/fake/claudron" if exe == "claudron" else original_which(exe))
        fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
        for state, category in [
            (compat.VaultMigrationState("old_format", (), 2, 3, ""), "claudron-migration"),
            (compat.VaultMigrationState("unknown", (), None, None, f"{vault}: probe unavailable"), "claudron-doctor"),
        ]:
            report = validate(fleet, _paths(fleet_dir), migration_reader=lambda path: state)
            rows = _of(report, category)
            assert len(rows) == 1 and "affects 6 bot(s)" in rows[0] and str(vault) in rows[0]
            assert category in WARNING_CATEGORIES
            assert not report.errors


def test_validate_warns_when_fleet_alerts_reach_only_the_managers_pane(fleet_dir, monkeypatch):
    """#2654: `validate` runs the alert-target check. The shared fixture's
    manager is a channel bot; without a fleet chat it has no chat of its own."""
    _env(monkeypatch)
    assert _of(_validate(fleet_dir), "alert-pane-only") == []
    path = fleet_dir / "fleet.yaml"
    text = path.read_text()
    assert text.count('  telegram_group_chat_id: "-100999"\n') == 1, "the fixture's fleet chat moved"
    path.write_text(text.replace('  telegram_group_chat_id: "-100999"\n', ""))
    found = _of(_validate(fleet_dir), "alert-pane-only")
    assert len(found) == 1 and found[0].startswith("fleet manager 'lead' has no Telegram chat"), found


def test_doctor_names_a_fleet_alert_sent_as_a_bot_that_is_not_the_manager(fleet_dir, monkeypatch):
    """#3127: doctor's fleet-yaml rung names `alert-sender` when the bot a fleet
    alert is sent as is not the fleet manager. Here the manager's own chat is
    another one, so worker-1, a channel bot in the fleet chat, sends the fleet
    timers' alerts there."""
    _env(monkeypatch)
    assert _of(_validate(fleet_dir), "alert-sender") == []
    path = fleet_dir / "fleet.yaml"
    text = path.read_text()
    anchor = "        handle: lead_bot\n"
    assert text.count(anchor) == 1, "the fixture's manager stanza moved"
    path.write_text(text.replace(anchor, anchor + '        chat_id: "-100888"\n'))
    found = _of(_validate(fleet_dir), "alert-sender")
    assert len(found) == 1 and "are sent as 'worker-1', not the fleet manager 'lead'" in found[0], found
    fleet, _md = load_fleet(path)
    report = DoctorReport()
    check_fleet_validation(fleet, _paths(fleet_dir), report)
    rung = next(c for c in report.checks if c.name == "fleet-yaml")
    assert rung.status == "warn" and "alert-sender" in rung.detail, rung.detail
