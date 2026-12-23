"""tests/test_requires_linking.py — `requires:` frontmatter linking with the
GRANT UNION (PR4 task 1, spec §10). A protocol can bring a skill with it, and a
skill brought that way must be symlinked, GRANTED (its `settings.local.json`
allow entries) AND recorded as equipment — never linked-but-ungranted (the
cycle-1 review B8 regression this task exists to close)."""

from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest

from claudlobby import defaults
from claudlobby.composer import (
    _resolve_fleet_ops_grants,
    _resolve_skill_grants,
    _resolve_skill_permissions,
    compose_bot,
    link_skills,
    resolve_effective_skills,
)
from claudlobby.config import load_fleet
from claudlobby.freshbox import audit_bot
from claudlobby.loader import iter_library_requires, library_requires, parse_frontmatter
from tests.package_fixtures import git_package, source_package
from tests.conftest import install_real_template
from claudlobby.paths import Paths
from claudlobby.plane.registry_emit import bot_payload
from claudlobby.validator import validate

# ---------------------------------------------------------------------------
# Fixture helpers — a fake protocol requiring a fake skill. Names are
# obviously fake (the repo is public): "gadget" / "widget" / "sprocket", never
# a real fleet or bot name.
# ---------------------------------------------------------------------------


def _write_protocol(
    root: Path, name: str, requires_skills: list[str] | None = None
) -> Path:
    """A minimal protocol file under library/protocols/, optionally declaring
    ``requires: {skills: [...]}``."""
    fm = f"title: {name}\n"
    if requires_skills is not None:
        fm += "requires:\n  skills: [" + ", ".join(requires_skills) + "]\n"
    p = root / "library" / "protocols" / f"{name}.md"
    p.write_text(f"---\n{fm}---\n\n# {name}\n\nProtocol body.\n")
    return p


def _write_skill(root: Path, name: str, tool_grants: list[str] | None = None) -> Path:
    """A minimal skill dir under library/skills/<name>/SKILL.md, optionally
    declaring additive ``tool_grants``."""
    d = root / "library" / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    fm = f"name: {name}\n"
    if tool_grants:
        fm += "tool_grants:\n" + "".join(f'  - "{g}"\n' for g in tool_grants)
    p = d / "SKILL.md"
    p.write_text(f"---\n{fm}---\n\n# {name}\n\nSkill body.\n")
    return p


def _equip(fleet_dir: Path, bot_id: str, **fields: list[str]) -> None:
    """Insert declared list fields (``protocols=[...]``, ``skills=[...]``)
    into a bot's stanza in the shared ``fleet_dir`` fixture's fleet.yaml —
    text surgery, the same convention ``tests/test_checkin_library.py`` uses."""
    text = (fleet_dir / "fleet.yaml").read_text()
    marker = f"    {bot_id}:\n"
    assert marker in text, f"bot {bot_id!r} not found in fleet.yaml"
    insert = "".join(f"      {k}: [{', '.join(v)}]\n" for k, v in fields.items())
    text = text.replace(marker, marker + insert, 1)
    (fleet_dir / "fleet.yaml").write_text(text)


def _no_skill_defaults(fleet_dir: Path) -> None:
    """Switch off the registry's skill defaults for the fixture fleet, so a
    test pins `requires:` linking alone. The manager role's `status` default
    (#2010) would otherwise join a manager's effective set; it is pinned by
    tests/test_manager_status_default.py."""
    text = (fleet_dir / "fleet.yaml").read_text()
    assert text.count("  accounts:\n") == 1
    (fleet_dir / "fleet.yaml").write_text(
        text.replace("  accounts:\n", "  system_defaults:\n    skills: false\n\n  accounts:\n")
    )


def _paths(fleet_dir: Path) -> Paths:
    # These tests deliberately replace package.library with their tiny
    # synthetic library. Carry the real universal skill into that isolated
    # fixture so the effective-skill resolver can link and grant it.
    source = git_package(fleet_dir)
    skill = fleet_dir / "library" / "skills" / "fleet-ops" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_bytes((source.library / "skills" / "fleet-ops" / "SKILL.md").read_bytes())
    return Paths(root=fleet_dir, fleet_dir=fleet_dir,
                 package=replace(source, library=fleet_dir / "library"))


def _fleet_ops_texts() -> tuple[str, dict[str, str]]:
    """The fleet-ops guide, and its reference's sections by title, each on one line."""
    skill = source_package().library / "skills" / "fleet-ops"
    guide = parse_frontmatter((skill / "SKILL.md").read_text(encoding="utf-8"))[1]
    _head, *sections = (skill / "command-reference.md").read_text(encoding="utf-8").split("\n## ")
    return " ".join(guide.split()), {text.split("\n", 1)[0]: " ".join(text.split()) for text in sections}


# ---------------------------------------------------------------------------
# loader.library_requires / iter_library_requires — the generic reader
# ---------------------------------------------------------------------------


class TestLibraryRequires:
    def _write(self, root: Path, rel: str, fm_extra: str = "") -> Path:
        p = root / f"{rel}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\ntitle: {rel}\n{fm_extra}---\n\n# {rel}\n")
        return p

    def test_requires_block_parses_generically(self, tmp_path):
        # a generic requires block, not skills-only — protocols -> guardrails
        # or skills -> mcp must parse the same way without a format change.
        p = self._write(
            tmp_path,
            "sprocket",
            "requires:\n  skills: [gadget-a, gadget-b]\n  guardrails: [widget-guard]\n",
        )
        assert library_requires(p) == {
            "skills": ["gadget-a", "gadget-b"],
            "guardrails": ["widget-guard"],
        }

    def test_absent_requires_block_returns_empty_dict(self, tmp_path):
        p = self._write(tmp_path, "plain")
        assert library_requires(p) == {}

    def test_missing_file_returns_empty_dict(self, tmp_path):
        assert library_requires(tmp_path / "ghost.md") == {}

    def test_non_dict_requires_returns_empty_dict_not_a_raise(self, tmp_path):
        p = self._write(tmp_path, "bad", "requires: not-a-mapping\n")
        assert library_requires(p) == {}

    def test_non_list_value_is_dropped_not_raised(self, tmp_path):
        # one malformed key among several must not sink the well-formed ones
        # (the `_read_tool_grants` posture, one door over).
        p = self._write(
            tmp_path,
            "half-bad",
            "requires:\n  skills: [gadget]\n  guardrails: not-a-list\n",
        )
        assert library_requires(p) == {"skills": ["gadget"]}

    def test_non_string_elements_are_dropped_not_raised(self, tmp_path):
        # review round 1, finding 3: an int/None/nested-list element inside an
        # otherwise well-formed list must not crash a downstream `.endswith`
        # (link_skills, _validate_library_requires) — dropped, never raised,
        # well-formed elements survive.
        p = self._write(
            tmp_path,
            "mixed",
            "requires:\n  skills: [alpha, 3, null, [nested, list], beta]\n",
        )
        assert library_requires(p) == {"skills": ["alpha", "beta"]}


class TestIterLibraryRequires:
    def test_resolves_single_entry(self, tmp_path):
        (tmp_path / "library" / "protocols").mkdir(parents=True)
        (tmp_path / "library" / "protocols" / "sprocket.md").write_text(
            "---\ntitle: Sprocket\nrequires:\n  skills: [gadget]\n---\n\n# Sprocket\n"
        )
        paths = Paths(root=tmp_path, fleet_dir=None, package=source_package())
        pairs = iter_library_requires(paths, "protocols", ["sprocket"])
        assert pairs == [("sprocket", {"skills": ["gadget"]})]

    def test_missing_entry_yields_empty_dict_not_skipped(self, tmp_path):
        paths = Paths(root=tmp_path, fleet_dir=None, package=source_package())
        assert iter_library_requires(paths, "protocols", ["ghost"]) == [("ghost", {})]

    def test_folder_expansion_resolves_members(self, tmp_path):
        d = tmp_path / "library" / "protocols" / "pack"
        d.mkdir(parents=True)
        (d / "one.md").write_text(
            "---\ntitle: One\nrequires:\n  skills: [a]\n---\n\n# One\n"
        )
        (d / "two.md").write_text("---\ntitle: Two\n---\n\n# Two\n")
        paths = Paths(root=tmp_path, fleet_dir=None, package=source_package())
        pairs = dict(iter_library_requires(paths, "protocols", ["pack/"]))
        assert pairs == {"pack/one": {"skills": ["a"]}, "pack/two": {}}


# ---------------------------------------------------------------------------
# composer.resolve_effective_skills — the effective-skill resolver
# ---------------------------------------------------------------------------


class TestResolveEffectiveSkills:
    def test_a_required_skill_joins_the_effective_set(self, fleet_dir):
        _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
        _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
        _equip(fleet_dir, "lead", protocols=["needs-gadget"])
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        bot = fleet.bots["lead"]
        assert "gadget" not in bot.skills  # never declared, only required
        is_manager = bot.bot_id in fleet.manager_bots()
        result = resolve_effective_skills(
            bot, fleet, _paths(fleet_dir), is_manager=is_manager
        )
        assert "gadget" in result

    def test_a_declared_skill_is_not_duplicated(self, fleet_dir):
        _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
        _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
        _write_skill(fleet_dir, "widget")
        _equip(fleet_dir, "lead", protocols=["needs-gadget"], skills=["widget", "gadget"])
        _no_skill_defaults(fleet_dir)
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        bot = fleet.bots["lead"]
        is_manager = bot.bot_id in fleet.manager_bots()
        result = resolve_effective_skills(
            bot, fleet, _paths(fleet_dir), is_manager=is_manager
        )
        # declared entries keep their order and come first; the requirement
        # (already declared) is not appended a second time.
        assert result == ["widget", "gadget", "fleet-ops"]

    def test_opting_out_of_the_protocol_drops_its_requirement(self, tmp_path, monkeypatch):
        root = _make_minimal_root(tmp_path)
        _write_protocol(root, "needs-gadget", requires_skills=["gadget"])
        _write_skill(root, "gadget", tool_grants=["Bash(gadget-tool *)"])
        # Task 1 does not wire a real role-default protocol (that is later
        # work per spec §10's "why this matters here"); patch the registry
        # for this test only, to prove the GENERIC opt-out mechanism.
        monkeypatch.setitem(
            defaults.REGISTRY,
            "protocols",
            replace(defaults.REGISTRY["protocols"], entries=("needs-gadget",)),
        )
        paths = Paths(root=root, fleet_dir=root, package=source_package())

        fleet_on, _ = load_fleet(_write_fleet_yaml(root, protocols_default=True))
        bot_on = fleet_on.bots["worker"]
        on = resolve_effective_skills(bot_on, fleet_on, paths, is_manager=False)
        assert "gadget" in on  # baseline: the default protocol brings it

        fleet_off, _ = load_fleet(_write_fleet_yaml(root, protocols_default=False))
        bot_off = fleet_off.bots["worker"]
        off = resolve_effective_skills(bot_off, fleet_off, paths, is_manager=False)
        assert "gadget" not in off  # opted out: neither the protocol nor its requirement

    def test_declaring_the_skill_directly_survives_the_protocol_opt_out(
        self, tmp_path, monkeypatch
    ):
        root = _make_minimal_root(tmp_path)
        _write_protocol(root, "needs-gadget", requires_skills=["gadget"])
        _write_skill(root, "gadget", tool_grants=["Bash(gadget-tool *)"])
        monkeypatch.setitem(
            defaults.REGISTRY,
            "protocols",
            replace(defaults.REGISTRY["protocols"], entries=("needs-gadget",)),
        )
        paths = Paths(root=root, fleet_dir=root, package=source_package())
        fleet_path = _write_fleet_yaml(root, protocols_default=False, worker_skills=["gadget"])
        fleet, _ = load_fleet(fleet_path)
        bot = fleet.bots["worker"]
        assert "needs-gadget" not in bot.protocols  # opted out, never declared either
        result = resolve_effective_skills(bot, fleet, paths, is_manager=False)
        assert "gadget" in result  # declared directly — survives the opt-out


def _make_minimal_root(tmp_path: Path) -> Path:
    root = tmp_path / "claudlobby"
    root.mkdir()
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "eng.md").write_text("# Eng\n\nBuild.\n")
    (root / "library" / "protocols").mkdir(parents=True)
    (root / "library" / "skills").mkdir(parents=True)
    (root / "library" / "guardrails").mkdir(parents=True)
    (root / "lib").mkdir()
    return root


def _write_fleet_yaml(
    root: Path,
    *,
    protocols_default: bool,
    worker_skills: list[str] | None = None,
) -> Path:
    skills_line = f"      skills: [{', '.join(worker_skills)}]\n" if worker_skills else ""
    fleet_path = root / "fleet.yaml"
    fleet_path.write_text(
        dedent(f"""\
        fleet:
          name: test-fleet
          manager: worker
          service_prefix: com.test
          system_defaults:
            protocols: {str(protocols_default).lower()}
          bots:
            worker:
              expertise: [eng]
        {skills_line}""")
    )
    return fleet_path


# ---------------------------------------------------------------------------
# The grant union — the cycle-1 B8 regression: linked but not granted
# ---------------------------------------------------------------------------


class TestGrantUnion:
    def test_status_coaching_uses_own_fleet_public_reads(self):
        """S2-05/S6-10: equipped status skills read liveness through the public
        CLI in the composed own-fleet shape. Default-socket tmux sees no bot on
        the fleet's private socket, and a `--fleet *` read matches no composed
        grant, so neither may appear in a runnable fence or a grant."""
        skills = source_package().library / "skills"
        for name in ("fleet-status", "selfcheck", "fleet-pulse", "fleet-digest"):
            text = (skills / name / "SKILL.md").read_text()
            front, body = text.split("---", 2)[1:]
            assert "--fleet" not in front, name
            fenced, in_fence = [], False
            for line in body.splitlines():
                if line.strip().startswith("```"):
                    in_fence = not in_fence
                elif in_fence:
                    fenced.append(line.strip())
            assert not any("tmux " in line for line in fenced), name
            assert not any("claudlobby --fleet" in line for line in fenced), name
            assert "tmux capture-pane" not in body and "tmux list-sessions" not in body, name
        assert "claudlobby --json fleet status" in (skills / "fleet-status" / "SKILL.md").read_text()
        assert "claudlobby --json fleet status" in (skills / "selfcheck" / "SKILL.md").read_text()
        assert "claudlobby --json bot session BOT_ID" in (
            skills / "fleet-pulse" / "SKILL.md").read_text()

    def test_default_fleet_ops_is_usable_without_worker_admin_grants(self, fleet_dir):
        # Exercise the actual manager role as well as the universal skill; a
        # blanket role grant would otherwise mask an unsafe default.
        role = source_package().library / "expertise" / "orchestration.md"
        (fleet_dir / "library" / "expertise" / "orchestration.md").write_bytes(role.read_bytes())
        text = (fleet_dir / "fleet.yaml").read_text().replace(
            "  accounts:\n", "  system_defaults: false\n\n  accounts:\n", 1
        )
        (fleet_dir / "fleet.yaml").write_text(text)
        (fleet_dir / "library" / "guardrails" / "no-push-main.md").write_text(
            '---\ntitle: No push to main\npermissions:\n  deny: ["Bash(git push *)"]\n---\n'
        )
        fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
        paths = _paths(fleet_dir)
        for bot_id in ("lead", "worker-1"):
            bot = fleet.bots[bot_id]
            assert "fleet-ops" not in bot.skills  # no manual equipment
            compose_bot(bot, fleet, paths, log=lambda m: None)
            assert (paths.bot_runtime(bot_id) / ".claude" / "skills" / "fleet-ops").is_symlink()
            settings = json.loads(
                (paths.bot_runtime(bot_id) / ".claude" / "settings.local.json").read_text()
            )
            allow = settings["permissions"]["allow"]
            deny = settings["permissions"]["deny"]
            assert {
                "Skill(fleet-ops)",
                "Skill(fleet-ops:*)",
                "Bash(claudlobby --json brief)",
                "Bash(claudlobby --json brief *)",
                "Bash(claudlobby --json fleet inbox)",
                "Bash(claudlobby --json fleet inbox *)",
                "Bash(claudlobby --json task list)",
                "Bash(claudlobby --json task list *)",
                "Bash(claudlobby --json config validate)",
                "Bash(claudlobby --json task admit *)",
                "Bash(claudlobby --json assignment accept *)",
                "Bash(claudlobby --json assignment progress *)",
                "Bash(claudlobby --json assignment block *)",
                "Bash(claudlobby --json assignment return *)",
                "Bash(claudlobby --json assignment complete *)",
                "Bash(claudlobby --json assignment fail *)",
                "Bash(claudlobby --json bot status *)",
                "Bash(claudlobby --json fleet status)",
                "Bash(claudlobby --json fleet uptime)",
                "Bash(claudlobby --json fleet uptime *)",
                "Bash(claudlobby --json fleet utilization)",
                "Bash(claudlobby --json bot usage *)",
                "Bash(claudlobby --json bot automation status *)",
                "Bash(claudlobby --json bot automation pause *)",
                "Bash(claudlobby --json bot automation resume *)",
                "Bash(claudlobby --json bot automation record *)",
                "Bash(claudlobby --json fleet usage)",
                "Bash(claudlobby --json fleet usage *)",
                "Bash(claudlobby --json workstream list)",
                "Bash(claudlobby --json workstream show *)",
            } <= set(allow)
            assert "Bash(git push *)" in deny
            assert "Bash" not in allow
            assert "Bash(python3 -I -c 'import uuid; print(uuid.uuid4())')" in allow
            operator_commands = (
                "host activate plan", "host job run sample", "host supervision reap-orphans",
                "host repos pull", "bot remove worker-1 --purge", "bot move worker-1 --to other",
                "bot create new", "library create skill new", "fleet setup new", "fleet move other",
                "config plan", "config diff plan", "migration apply plan", "plane emit --file request.json",
                "plane emit-batch --file request.json", "_task-recheck-tick",
                "host owner initialize", "host owner confirm", "host owner revoke", "host owner status",
                "task permission approve p", "task permission decline p", "task permission revoke p",
            )
            patterns = [rule[5:-1] for rule in allow if rule.startswith("Bash(") and rule.endswith(")")]
            for command in operator_commands:
                assert not any(fnmatchcase("claudlobby --json " + command, pattern)
                               for pattern in patterns), command
            cli_patterns = [p for p in patterns if p.startswith("claudlobby ")]
            assert not any("--fleet" in p or "--root" in p for p in cli_patterns)
            assert not any("systemctl" in grant or "launchctl" in grant for grant in allow)
            lifecycle = {grant for grant in allow
                         if grant.startswith("Bash(claudlobby --json bot ")
                         and any(f" bot {verb} " in grant for verb in ("start", "stop", "restart"))}
            assert {f"Bash(claudlobby bot {verb} --help)"
                    for verb in ("start", "stop", "restart")} <= set(allow)
            if bot_id == "lead":
                assert "Bash(claudlobby --json fleet reload)" in allow
                assert lifecycle == {
                    "Bash(claudlobby --json bot restart lead)",
                    "Bash(claudlobby --json bot restart lead --fresh)",
                    "Bash(claudlobby --json bot start worker-1)",
                    "Bash(claudlobby --json bot stop worker-1)",
                    "Bash(claudlobby --json bot restart worker-1)",
                    "Bash(claudlobby --json bot stop worker-1 --reason *)",
                    "Bash(claudlobby --json bot stop worker-1 --now)",
                    "Bash(claudlobby --json bot stop worker-1 --now --reason *)",
                    "Bash(claudlobby --json bot stop worker-1 --cancel)",
                    "Bash(claudlobby --json bot restart worker-1 --ceiling *)",
                    "Bash(claudlobby --json bot restart worker-1 --fresh)",
                }
            else:
                assert "Bash(claudlobby --json fleet reload)" not in allow
                assert lifecycle == {"Bash(claudlobby --json bot restart worker-1)",
                                     "Bash(claudlobby --json bot restart worker-1 --fresh)"}
            assert not [
                f for f in audit_bot(bot, fleet, paths)
                if f.kind in {"orphan_grant", "under_grant"}
            ], bot_id
            manager_grants = {
                "Bash(claudlobby --json task assign *)",
                "Bash(claudlobby --json assignment deliver *)",
                "Bash(claudlobby --json task withdraw *)",
                "Bash(claudlobby --json task reassign *)",
                "Bash(claudlobby --json assignment reschedule *)",
                "Bash(claudlobby --json task escalate *)",
                "Bash(claudlobby --json task nudge *)",
                "Bash(claudlobby --json task move *)",
                "Bash(claudlobby --json workstream open *)",
                "Bash(claudlobby --json workstream progress *)",
                "Bash(claudlobby --json workstream renew *)",
                "Bash(claudlobby --json workstream block *)",
                "Bash(claudlobby --json workstream unblock *)",
                "Bash(claudlobby --json workstream close *)",
                "Bash(claudlobby --json workstream prune *)",
            }
            if bot_id == "lead":
                assert manager_grants <= set(allow)
            else:
                assert manager_grants.isdisjoint(allow)

    @pytest.mark.pin("what fleet-ops says only a manager runs", steps="the note in the test itself")
    def test_fleet_ops_says_the_manager_runs_task_escalate_and_task_nudge(self, fleet_dir):
        """#2574. Every bot reads fleet-ops, and neither door checks a role. Fleet-ops grants both commands
        only to the manager, but a worker's other grants can cover them (an `allow_all` expertise adds a bare
        `Bash`), so the sentences claim fleet-ops' grants alone: the manager runs them, a worker leaves them
        to the manager, and each route they give a worker instead is one fleet-ops grants every bot."""
        fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
        grants = {bot_id: set(_resolve_fleet_ops_grants(fleet.bots[bot_id], fleet)) for bot_id in ("lead", "worker-1")}
        for command in ("task escalate", "task nudge"):
            grant = f"Bash(claudlobby --json {command} *)"
            assert grant in grants["lead"] and grant not in grants["worker-1"], command
        assert "Bash(claudlobby --json assignment block *)" in grants["worker-1"]
        text = (source_package().library / "skills" / "fleet-ops" / "SKILL.md").read_text()
        assert '"Bash(claudlobby --json message send *)"' in text.split("---", 2)[1]   # the skill grants it to every bot
        start = text.index("For a setback,")
        para = " ".join(text[start:text.index("\n\n", start)].split())
        guide, reference = _fleet_ops_texts()
        assert "`task withdraw`, `reassign`, `move`, `escalate` or `nudge`" in guide.split("**For the fleet manager.**")[1]
        rules, forms = reference["Rules by command"], reference["Task lifecycle"]
        assert ("The manager records a request for human guidance (`task escalate`) and a nudge on an open task "
                "(`task nudge`).") in rules
        assert "The manager records a request for human guidance" in forms and "`task escalate TASK_ID" in forms
        assert "The manager records a nudge on an open task" in forms and "task nudge TASK_ID" in forms
        for place in (para, rules, forms):
            assert ", use `task escalate" not in place and ", use `claudlobby --json task nudge" not in place
        assert "Fleet-ops grants both commands only to the manager" in rules and "granted neither" not in rules
        assert "a worker leaves them to the manager even where its own permissions would let it run them" in rules
        assert "A worker that waits on something outside its assignment records" in para
        assert "`assignment block ASSIGNMENT_ID --reason TEXT`" in para and "(`message send`, below)" in para

    def test_fleet_ops_sends_the_manager_to_the_sections_with_its_commands(self, fleet_dir):
        """#2849. Every bot reads the guide on every call, and the reference only when it opens it. So the
        guide's line for the manager names the sections to open, and each command that fleet-ops grants only
        to the manager is in a section the guide points to."""
        fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
        lead, worker = (set(_resolve_fleet_ops_grants(fleet.bots[bot_id], fleet)) for bot_id in ("lead", "worker-1"))
        guide, reference = _fleet_ops_texts()
        line = guide.split("**For the fleet manager.**")[1].split("These rules hold without it:")[0]
        assert {title for title in reference if f"§{title}" in line} == {
            "Bot lifecycle", "Fleet sweeps and alerts", "Workstreams", "Task lifecycle"}
        pointed = [text for title, text in reference.items() if f"§{title}" in guide]
        assert lead - worker
        for grant in sorted(lead - worker):
            group, verb = re.match(r"Bash\(claudlobby --json ([a-z]+) ([a-z-]+)", grant).groups()
            assert any(re.search(rf"\b{group} (?:[a-z]+/)*{verb}\b", text) for text in pointed), grant

    def test_each_section_the_fleet_ops_guide_points_to_is_in_its_reference(self):
        guide, reference = _fleet_ops_texts()
        for after in guide.split("§")[1:]:
            assert after.startswith(("X` below means", *reference)), after[:40]

    def test_the_fleet_ops_guide_and_its_answers_page_name_the_same_things_a_bot_sees(self):
        """The guide says what a bot sees and what holds until it has read the page. A page without that heading
        leaves the bot with the short rule only, and nothing reports it."""
        skill = source_package().library / "skills" / "fleet-ops"
        rows = re.findall(r"(?m)^\| (.+?) \| (.+?) \|$", (skill / "SKILL.md").read_text(encoding="utf-8"))
        assert rows[0] == ("You see", "Until you have read it") and all(until for _seen, until in rows)
        headings = re.findall(r"(?m)^## (.+)$", (skill / "answers.md").read_text(encoding="utf-8"))
        assert [heading.removeprefix("Deadline watch: ").lower() for heading in headings] == [
            seen.lower() for seen, _until in rows[1:]]

    def test_every_page_a_standing_text_names_is_beside_its_skill(self):
        """A guide, protocol, guardrail or integration that sends a bot to a page keeps only the trigger and a safe
        state. Every bot gets the whole skill folder, so a page in it reaches each bot that is told to read it."""
        library = source_package().library
        named = {(text.relative_to(library).as_posix(), *page) for text in library.rglob("*.md")
                 for page in re.findall(r"\.claude/skills/([\w-]+)/([\w.-]+\.md)", text.read_text(encoding="utf-8"))}
        assert ("skills/fleet-ops/SKILL.md", "fleet-ops", "answers.md") in named      # the scan sees a pointer
        assert [n for n in sorted(named) if not (library / "skills" / n[1] / n[2]).is_file()] == []

    def test_a_required_skill_is_symlinked(self, fleet_dir):
        _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
        _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
        _equip(fleet_dir, "lead", protocols=["needs-gadget"])
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        paths = _paths(fleet_dir)
        bot = fleet.bots["lead"]
        compose_bot(bot, fleet, paths, log=lambda m: None)
        link = paths.bot_runtime("lead") / ".claude" / "skills" / "gadget"
        assert link.is_symlink()

    def test_a_required_skill_is_GRANTED_not_only_linked(self, fleet_dir):
        # cycle-1 B8: settings compose BEFORE link_skills, so linking alone
        # passes the symlink test above and fails this one if the two
        # resolvers (_resolve_skill_permissions / _resolve_skill_grants)
        # still iterate bot.skills instead of the effective set.
        _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
        _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
        _equip(fleet_dir, "lead", protocols=["needs-gadget"])
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        paths = _paths(fleet_dir)
        bot = fleet.bots["lead"]
        compose_bot(bot, fleet, paths, log=lambda m: None)
        settings = json.loads(
            (paths.bot_runtime("lead") / ".claude" / "settings.local.json").read_text()
        )
        allow = settings["permissions"]["allow"]
        assert "Skill(gadget)" in allow
        assert "Skill(gadget:*)" in allow
        assert "Bash(gadget-tool *)" in allow  # the skill's own tool_grants entry

    def test_an_opted_out_protocols_skill_is_neither_linked_nor_granted(
        self, fleet_dir, monkeypatch
    ):
        # review round 1, finding 2: the opt-out's POSITIVE direction (the
        # skill is absent from resolve_effective_skills) is pinned at the
        # resolver by TestResolveEffectiveSkills.test_opting_out_of_the_
        # protocol_drops_its_requirement; the OVER-GRANT direction — that an
        # opted-out requirement never reaches the composed artifact — was not.
        # This proves it at compose_bot's actual output: neither symlinked nor
        # granted.
        _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
        _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
        # Task 1 does not wire a real role-default protocol (later work, spec
        # §10); patch the registry for this test only, to prove the GENERIC
        # opt-out mechanism reaches the composed artifact, not just the
        # resolver's return value.
        monkeypatch.setitem(
            defaults.REGISTRY,
            "protocols",
            replace(defaults.REGISTRY["protocols"], entries=("needs-gadget",)),
        )
        text = (fleet_dir / "fleet.yaml").read_text().replace(
            "  accounts:\n",
            "  system_defaults:\n    protocols: false\n\n  accounts:\n",
            1,
        )
        (fleet_dir / "fleet.yaml").write_text(text)
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        paths = _paths(fleet_dir)
        bot = fleet.bots["lead"]
        assert "needs-gadget" not in bot.protocols  # opted out, never declared either

        compose_bot(bot, fleet, paths, log=lambda m: None)
        settings = json.loads(
            (paths.bot_runtime("lead") / ".claude" / "settings.local.json").read_text()
        )
        allow = settings["permissions"]["allow"]
        assert "Skill(gadget)" not in allow
        assert "Skill(gadget:*)" not in allow
        assert "Bash(gadget-tool *)" not in allow
        assert not (
            paths.bot_runtime("lead") / ".claude" / "skills" / "gadget"
        ).exists()


# ---------------------------------------------------------------------------
# The unresolvable-requirement error — one defect, one error, library-wide
# ---------------------------------------------------------------------------


def test_an_unresolvable_requirement_is_one_library_wide_error(fleet_dir):
    _write_protocol(fleet_dir, "broken-protocol", requires_skills=["nonexistent-skill"])
    # three bots equip the broken protocol
    _equip(fleet_dir, "lead", protocols=["broken-protocol"])
    _equip(fleet_dir, "worker-1", protocols=["broken-protocol"])
    text = (fleet_dir / "fleet.yaml").read_text()
    text += (
        "    worker-2:\n"
        "      expertise: [software-engineering]\n"
        "      protocols: [broken-protocol]\n"
        "      telegram:\n"
        "        handle: worker2_bot\n"
        "        token_env: TELEGRAM_TOKEN_WORKER2\n"
    )
    (fleet_dir / "fleet.yaml").write_text(text)
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)

    report = validate(fleet, paths)

    matches = [e for e in report.errors if "broken-protocol" in e]
    assert len(matches) == 1, matches  # one defect (the file), one error
    assert "nonexistent-skill" in matches[0]


def test_an_unresolvable_requirement_errors_even_when_no_bot_equips_it(fleet_dir):
    # review round 1, finding 4a: the rule is library-wide, so the defect must
    # still be caught when nothing equips the protocol — the exact case a
    # per-bot check would silently pass.
    _write_protocol(fleet_dir, "unequipped-broken", requires_skills=["nonexistent-skill"])
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)

    report = validate(fleet, paths)

    matches = [e for e in report.errors if "unequipped-broken" in e]
    assert len(matches) == 1, matches
    assert "nonexistent-skill" in matches[0]


def test_a_non_string_requires_entry_is_reported_once_per_file(fleet_dir):
    # review round 1, finding 3: a dropped non-string element must not be
    # silent — one error per protocol FILE, same "one defect, one error" rule.
    (fleet_dir / "library" / "protocols" / "mixed-protocol.md").write_text(
        "---\ntitle: mixed-protocol\nrequires:\n  skills: [3]\n---\n\n"
        "# mixed-protocol\n\nBody.\n"
    )
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)

    report = validate(fleet, paths)

    matches = [e for e in report.errors if "mixed-protocol" in e]
    assert len(matches) == 1, matches
    assert "non-string" in matches[0]


def test_two_protocols_requiring_one_skill_yield_it_once(fleet_dir):
    # review round 1, finding 4b: cross-protocol dedup, not just within one
    # protocol's own list or against a declared skill.
    _write_protocol(fleet_dir, "needs-gadget-a", requires_skills=["gadget"])
    _write_protocol(fleet_dir, "needs-gadget-b", requires_skills=["gadget"])
    _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
    _equip(fleet_dir, "lead", protocols=["needs-gadget-a", "needs-gadget-b"])
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    bot = fleet.bots["lead"]
    is_manager = bot.bot_id in fleet.manager_bots()

    result = resolve_effective_skills(bot, fleet, paths, is_manager=is_manager)

    assert result.count("gadget") == 1


# ---------------------------------------------------------------------------
# The plane registry keyframe — #1405: effective, not declared
# ---------------------------------------------------------------------------


def test_the_registry_keyframe_records_the_effective_skills(fleet_dir):
    _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
    _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
    _equip(fleet_dir, "lead", protocols=["needs-gadget"])
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    bot = fleet.bots["lead"]
    assert "gadget" not in bot.skills  # DECLARED list carries nothing

    eq = bot_payload(paths, fleet, bot, None)["equipment"]
    assert "gadget" in eq["skills"]  # EFFECTIVE list carries the requirement


# ---------------------------------------------------------------------------
# freshbox — a required skill's grants must trace, never read as orphaned
# ---------------------------------------------------------------------------


def test_freshbox_traces_a_required_skills_grants(fleet_dir):
    _write_protocol(fleet_dir, "needs-gadget", requires_skills=["gadget"])
    _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
    _equip(fleet_dir, "lead", protocols=["needs-gadget"])
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    bot = fleet.bots["lead"]

    findings = audit_bot(bot, fleet, paths)
    orphans = [f for f in findings if f.kind == "orphan_grant"]
    assert not any("gadget-tool" in f.detail for f in orphans), orphans
    assert not any("Skill(gadget" in f.detail for f in orphans), orphans


# ---------------------------------------------------------------------------
# Existing declared skills keep their order beside the universal default
# ---------------------------------------------------------------------------


def test_a_fleet_with_no_requires_composes_exactly_the_declared_grants(fleet_dir):
    """Direct counter to a self-cancelling comparison (review round 1, finding
    1): a prior version of this test composed the SAME (post-change) code path
    twice, differing only in whether resolve_effective_skills was the real one
    or a stand-in returning the identical list on a fixture with no
    `requires:` — the two arms could never disagree, so the test could not
    catch a regression anywhere else in compose_settings_local's layering.
    This pins the FULL composed permissions.allow LITERALLY instead: no
    protocol in scope declares `requires:` (report-back, the only one this
    fleet composes by default, does not), so every entry below must trace to
    the two declared skills, the universal fleet-ops skill and its role
    grants, or the configured default resume Skill. `channels: []` suppresses
    the default Telegram plugin grants."""
    _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
    _write_skill(fleet_dir, "widget", tool_grants=["Bash(widget-tool *)"])
    _equip(fleet_dir, "lead", skills=["gadget", "widget"], channels=[])
    _no_skill_defaults(fleet_dir)
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    bot = fleet.bots["lead"]

    compose_bot(bot, fleet, paths, log=lambda m: None)
    settings = json.loads(
        (paths.bot_runtime("lead") / ".claude" / "settings.local.json").read_text()
    )
    assert settings["permissions"]["allow"] == [
        "Glob",
        "Grep",
        "Read",
        "Skill(gadget)",
        "Skill(gadget:*)",
        "Skill(widget)",
        "Skill(widget:*)",
        "Skill(fleet-ops)",
        "Skill(fleet-ops:*)",
        "Skill(claudna:session)",  # configured default resume invocation only
        "Bash(gadget-tool *)",
        "Bash(widget-tool *)",
        "Bash(python3 -I -c 'import uuid; print(uuid.uuid4())')",
        "Bash(claudlobby --help)",
        "Bash(claudlobby brief --help)",
        "Bash(claudlobby library list --help)",
        "Bash(claudlobby config explain --help)",
        "Bash(claudlobby task list --help)",
        "Bash(claudlobby task show --help)",
        "Bash(claudlobby task reviews --help)",
        "Bash(claudlobby task admit --help)",
        "Bash(claudlobby task assign --help)",
        "Bash(claudlobby task withdraw --help)",
        "Bash(claudlobby task reassign --help)",
        "Bash(claudlobby task escalate --help)",
        "Bash(claudlobby task nudge --help)",
        "Bash(claudlobby workstream --help)",
        "Bash(claudlobby bot status --help)",
        "Bash(claudlobby bot session --help)",
        "Bash(claudlobby bot logs --help)",
        "Bash(claudlobby fleet status --help)",
        "Bash(claudlobby fleet logs --help)",
        "Bash(claudlobby fleet uptime --help)",
        "Bash(claudlobby fleet utilization --help)",
        "Bash(claudlobby bot usage --help)",
        "Bash(claudlobby bot start --help)",
        "Bash(claudlobby bot stop --help)",
        "Bash(claudlobby bot restart --help)",
        "Bash(claudlobby bot handoff --help)",
        "Bash(claudlobby bot interrupt --help)",
        "Bash(claudlobby bot compact --help)",
        "Bash(claudlobby bot automation --help)",
        "Bash(claudlobby fleet usage --help)",
        "Bash(claudlobby fleet start --help)",
        "Bash(claudlobby fleet stop --help)",
        "Bash(claudlobby fleet restart --help)",
        "Bash(claudlobby fleet reconcile --help)",
        "Bash(claudlobby fleet reload --help)",
        "Bash(claudlobby fleet pulse --help)",
        "Bash(claudlobby fleet notify --help)",
        "Bash(claudlobby event list --help)",
        "Bash(claudlobby event show --help)",
        "Bash(claudlobby assignment --help)",
        "Bash(claudlobby assignment show --help)",
        "Bash(claudlobby assignment accept --help)",
        "Bash(claudlobby assignment deliver --help)",
        "Bash(claudlobby assignment reschedule --help)",
        "Bash(claudlobby assignment progress --help)",
        "Bash(claudlobby assignment block --help)",
        "Bash(claudlobby assignment return --help)",
        "Bash(claudlobby assignment complete --help)",
        "Bash(claudlobby assignment fail --help)",
        "Bash(claudlobby message show --help)",
        "Bash(claudlobby message receipt --help)",
        "Bash(claudlobby message wait --help)",
        "Bash(claudlobby message send --help)",
        "Bash(claudlobby message reply --help)",
        "Bash(claudlobby fleet reports submit --help)",
        "Bash(claudlobby fleet reports list --help)",
        "Bash(claudlobby fleet reports ack --help)",
        "Bash(claudlobby fleet inbox --help)",
        "Bash(claudlobby request show --help)",
        "Bash(claudlobby --json context show)",
        "Bash(claudlobby --json library list)",
        "Bash(claudlobby --json config explain)",
        "Bash(claudlobby --json config explain *)",
        "Bash(claudlobby --json brief)",
        "Bash(claudlobby --json brief *)",
        "Bash(claudlobby --json task list)",
        "Bash(claudlobby --json task list *)",
        "Bash(claudlobby --json task show *)",
        "Bash(claudlobby --json task reviews *)",
        "Bash(claudlobby --json assignment show *)",
        "Bash(claudlobby --json message show *)",
        "Bash(claudlobby --json message receipt *)",
        "Bash(claudlobby --json message wait *)",
        "Bash(claudlobby --json message send *)",
        "Bash(claudlobby --json message reply *)",
        "Bash(claudlobby --json fleet reports submit *)",
        "Bash(claudlobby --json fleet reports list)",
        "Bash(claudlobby --json fleet reports list *)",
        "Bash(claudlobby --json fleet reports ack *)",
        "Bash(claudlobby --json fleet inbox)",
        "Bash(claudlobby --json fleet inbox *)",
        "Bash(claudlobby --json request show *)",
        "Bash(claudlobby --json workstream list)",
        "Bash(claudlobby --json workstream show *)",
        "Bash(claudlobby --json bot status *)",
        "Bash(claudlobby --json fleet status)",
        "Bash(claudlobby --json fleet uptime)",
        "Bash(claudlobby --json fleet uptime *)",
        "Bash(claudlobby --json fleet utilization)",
        "Bash(claudlobby --json bot usage *)",
        "Bash(claudlobby --json bot automation status *)",
        "Bash(claudlobby --json bot automation pause *)",
        "Bash(claudlobby --json bot automation resume *)",
        "Bash(claudlobby --json bot automation record *)",
        "Bash(claudlobby --json fleet usage)",
        "Bash(claudlobby --json fleet usage *)",
        "Bash(claudlobby --json fleet reconcile)",
        "Bash(claudlobby bot capabilities --help)",
        "Bash(claudlobby bot show --help)",
        "Bash(claudlobby project list --help)",
        "Bash(claudlobby project show --help)",
        "Bash(claudlobby task permission request --help)",
        "Bash(claudlobby task permission show --help)",
        "Bash(claudlobby task permission check --help)",
        "Bash(claudlobby --json bot capabilities *)",
        "Bash(claudlobby --json bot show *)",
        "Bash(claudlobby --json project list)",
        "Bash(claudlobby --json project show *)",
        "Bash(claudlobby --json task permission request *)",
        "Bash(claudlobby --json task permission show *)",
        "Bash(claudlobby --json task permission check *)",
        "Bash(claudlobby --json config validate)",
        "Bash(claudlobby --json task admit *)",
        "Bash(claudlobby --json assignment accept *)",
        "Bash(claudlobby --json assignment progress *)",
        "Bash(claudlobby --json assignment block *)",
        "Bash(claudlobby --json assignment return *)",
        "Bash(claudlobby --json assignment complete *)",
        "Bash(claudlobby --json assignment fail *)",
        "Bash(claudlobby --json task assign *)",
        "Bash(claudlobby --json assignment deliver *)",
        "Bash(claudlobby --json task withdraw *)",
        "Bash(claudlobby --json task reassign *)",
        "Bash(claudlobby --json assignment reschedule *)",
        "Bash(claudlobby --json task escalate *)",
        "Bash(claudlobby --json task nudge *)",
        "Bash(claudlobby --json task move *)",
        "Bash(claudlobby --json workstream open *)",
        "Bash(claudlobby --json workstream progress *)",
        "Bash(claudlobby --json workstream renew *)",
        "Bash(claudlobby --json workstream block *)",
        "Bash(claudlobby --json workstream unblock *)",
        "Bash(claudlobby --json workstream close *)",
        "Bash(claudlobby --json workstream prune *)",
        "Bash(claudlobby --json fleet reload)",
        "Bash(claudlobby --json fleet pulse)",
        "Bash(claudlobby --json event list)",
        "Bash(claudlobby --json event list *)",
        "Bash(claudlobby --json event show *)",
        "Bash(claudlobby --json fleet logs)",
        "Bash(claudlobby --json fleet logs --lines *)",
        "Bash(claudlobby --json fleet notify --level * --event * --message *)",
        "Bash(claudlobby --json fleet start --workers)",
        "Bash(claudlobby --json fleet stop --workers)",
        "Bash(claudlobby --json fleet restart --workers)",
        "Bash(claudlobby --json fleet stop --workers --now)",
        "Bash(claudlobby --json fleet stop --workers --cancel)",
        "Bash(claudlobby --json bot session worker-1)",
        "Bash(claudlobby --json bot logs worker-1)",
        "Bash(claudlobby --json bot logs worker-1 --lines *)",
        "Bash(claudlobby --json bot handoff worker-1)",
        "Bash(claudlobby --json bot handoff worker-1 --check)",
        "Bash(claudlobby --json bot interrupt worker-1)",
        "Bash(claudlobby --json bot compact worker-1)",
        "Bash(claudlobby --json bot start worker-1)",
        "Bash(claudlobby --json bot stop worker-1)",
        "Bash(claudlobby --json bot restart worker-1)",
        "Bash(claudlobby --json bot stop worker-1 --reason *)",
        "Bash(claudlobby --json bot stop worker-1 --now)",
        "Bash(claudlobby --json bot stop worker-1 --now --reason *)",
        "Bash(claudlobby --json bot stop worker-1 --cancel)",
        "Bash(claudlobby --json bot restart worker-1 --ceiling *)",
        "Bash(claudlobby --json bot restart worker-1 --fresh)",
        "Bash(claudlobby --json bot session lead)",
        "Bash(claudlobby --json bot logs lead)",
        "Bash(claudlobby --json bot logs lead --lines *)",
        "Bash(claudlobby --json bot restart lead)",
        "Bash(claudlobby --json bot restart lead --fresh)",
        "Bash(claudlobby --json bot compact lead --request-id *)",
    ]
    linked = sorted(
        p.name for p in (paths.bot_runtime("lead") / ".claude" / "skills").iterdir()
    )
    assert linked == ["fleet-ops", "gadget", "widget"]


def test_effective_skills_adds_only_the_universal_default_without_protocol_requires(
    fleet_dir,
):
    """Without protocol requirements or the registry's skill defaults, only
    fleet-ops joins declared skills."""
    _no_skill_defaults(fleet_dir)
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    for bot_id in ("lead", "worker-1"):
        bot = fleet.bots[bot_id]
        is_manager = bot.bot_id in fleet.manager_bots()
        assert resolve_effective_skills(bot, fleet, paths, is_manager=is_manager) == [
            *bot.skills, "fleet-ops"
        ]


def test_a_briefing_stanza_equips_the_skill_its_timers_fire(fleet_dir):
    """#1819: the briefing: stanza composes timers that send /briefing into the
    bot's own session, and presence of the stanza equips the bot -- so the
    skill those timers invoke comes with it. A stanza alone used to compose the
    timers and no skill, and Claude Code rejected every /briefing locally while
    the send read as delivered."""
    _write_skill(fleet_dir, "briefing")
    text = (fleet_dir / "fleet.yaml").read_text()
    marker = "    lead:\n"
    assert text.count(marker) == 1
    stanza = "      briefing:\n        slots:\n          morning: '*-*-* 08:30:00'\n"
    (fleet_dir / "fleet.yaml").write_text(text.replace(marker, marker + stanza))
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)

    compose_bot(fleet.bots["lead"], fleet, paths, log=lambda m: None)
    assert (paths.bot_runtime("lead") / ".claude" / "skills" / "briefing").is_dir()


# ---------------------------------------------------------------------------
# link_skills — keyword-only, required `skills`
# ---------------------------------------------------------------------------


def test_link_skills_requires_the_skills_kwarg(fleet_dir):
    """`skills` is keyword-only and REQUIRED — never defaulted to bot.skills,
    which is exactly how the two lists would silently diverge again."""
    import inspect

    sig = inspect.signature(link_skills)
    param = sig.parameters["skills"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


def test_link_skills_links_the_list_it_is_given_not_bot_skills(fleet_dir):
    _write_skill(fleet_dir, "gadget")
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    bot = fleet.bots["lead"]
    assert not bot.skills  # nothing declared
    link_skills(bot, paths, lambda m: None, skills=["gadget"])
    link = paths.bot_runtime("lead") / ".claude" / "skills" / "gadget"
    assert link.is_symlink()


# ---------------------------------------------------------------------------
# _resolve_skill_permissions / _resolve_skill_grants — now list[str]-shaped
# ---------------------------------------------------------------------------


def test_resolve_skill_permissions_takes_a_plain_list(fleet_dir):
    assert _resolve_skill_permissions(["gadget"]) == ["Skill(gadget)", "Skill(gadget:*)"]


def test_resolve_skill_grants_takes_a_plain_list(fleet_dir):
    _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
    paths = _paths(fleet_dir)
    assert _resolve_skill_grants(["gadget"], paths) == ["Bash(gadget-tool *)"]


# ---------------------------------------------------------------------------
# Integrations (#2476): an integration's ``requires:`` brings skills and
# protocols, and deleting the integration takes them away again
# ---------------------------------------------------------------------------


def _write_integration(
    root: Path,
    name: str,
    *,
    title: str,
    requires_skills: list[str] | None = None,
    requires_protocols: list[str] | None = None,
) -> Path:
    """A minimal integration doc under library/integrations/, optionally
    declaring ``requires: {skills: [...], protocols: [...]}``."""
    fm = f"title: {title}\n"
    if requires_skills is not None or requires_protocols is not None:
        fm += "requires:\n"
        if requires_skills is not None:
            fm += "  skills: [" + ", ".join(requires_skills) + "]\n"
        if requires_protocols is not None:
            fm += "  protocols: [" + ", ".join(requires_protocols) + "]\n"
    p = root / "library" / "integrations" / f"{name}.md"
    p.write_text(f"---\n{fm}---\n\n# {title}\n\nIntegration body.\n")
    return p


def _equip_sprocket(fleet_dir: Path) -> None:
    """The ``sprocket`` integration requires the ``gadget`` skill and the
    ``gadget-incidents`` protocol, which in turn requires the ``widget`` skill.
    The lead declares the integration and nothing else. The fixture's stub
    template is dropped, so compose renders the package's real one."""
    _write_skill(fleet_dir, "gadget", tool_grants=["Bash(gadget-tool *)"])
    _write_skill(fleet_dir, "widget")
    _write_protocol(fleet_dir, "gadget-incidents", requires_skills=["widget"])
    _write_integration(
        fleet_dir, "sprocket", title="Sprocket Service",
        requires_skills=["gadget"], requires_protocols=["gadget-incidents"],
    )
    _equip(fleet_dir, "lead", integrations=["sprocket"])
    _no_skill_defaults(fleet_dir)
    (fleet_dir / "templates" / "claude.md.j2").unlink()


def _compose_lead(fleet_dir: Path, bot_id: str = "lead") -> tuple[Path, list[str], str]:
    """Compose a bot (the lead by default) for real; return its directory, allow rules and CLAUDE.md."""
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    compose_bot(fleet.bots[bot_id], fleet, paths, log=lambda m: None)
    bot_dir = paths.bot_runtime(bot_id)
    settings = json.loads((bot_dir / ".claude" / "settings.local.json").read_text())
    return bot_dir, settings["permissions"]["allow"], (bot_dir / "CLAUDE.md").read_text()


# What the sprocket integration brings into the lead's composed files.
_SPROCKET_SKILLS = ("gadget", "widget")
_SPROCKET_RULES = (
    "Skill(gadget)", "Skill(gadget:*)", "Bash(gadget-tool *)",
    "Skill(widget)", "Skill(widget:*)",
)
_SPROCKET_SECTIONS = ("## Integrations", "### Sprocket Service", "### gadget-incidents")


def test_an_integration_brings_its_required_skill_and_protocol(fleet_dir):
    _equip_sprocket(fleet_dir)

    bot_dir, allow, claude_md = _compose_lead(fleet_dir)

    for skill in _SPROCKET_SKILLS:
        link = bot_dir / ".claude" / "skills" / skill
        assert link.is_symlink(), skill
        assert link.resolve() == (fleet_dir / "library" / "skills" / skill).resolve()
    for rule in _SPROCKET_RULES:
        assert rule in allow, rule
    for heading in _SPROCKET_SECTIONS:
        assert heading in claude_md, heading


def test_removing_the_integration_removes_what_it_brought(fleet_dir):
    # Delete the integrations: line and compose the same bot again: no skill
    # link, allow rule or CLAUDE.md section the integration brought is left.
    _equip_sprocket(fleet_dir)
    bot_dir, allow, claude_md = _compose_lead(fleet_dir)
    assert all((bot_dir / ".claude" / "skills" / s).is_symlink() for s in _SPROCKET_SKILLS)
    assert all(rule in allow for rule in _SPROCKET_RULES)
    assert all(heading in claude_md for heading in _SPROCKET_SECTIONS)
    text = (fleet_dir / "fleet.yaml").read_text()
    line = "      integrations: [sprocket]\n"
    assert text.count(line) == 1
    (fleet_dir / "fleet.yaml").write_text(text.replace(line, "", 1))

    bot_dir, allow, claude_md = _compose_lead(fleet_dir)

    for skill in _SPROCKET_SKILLS:
        link = bot_dir / ".claude" / "skills" / skill
        assert not link.exists() and not link.is_symlink(), skill
    for rule in _SPROCKET_RULES:
        assert rule not in allow, rule
    for heading in _SPROCKET_SECTIONS:
        assert heading not in claude_md, heading
    # The second compose ran and kept what the bot still equips.
    assert "Skill(fleet-ops)" in allow
    assert "### Report-Back Protocol" in claude_md


def test_an_unknown_name_an_integration_requires_is_an_error(fleet_dir):
    _write_skill(fleet_dir, "gadget")
    _write_protocol(fleet_dir, "gadget-incidents")
    _write_integration(
        fleet_dir, "sprocket", title="Sprocket Service",
        requires_skills=["gadget"], requires_protocols=["gadget-incidents"],
    )
    _write_integration(
        fleet_dir, "broken-sprocket", title="Broken Sprocket",
        requires_skills=["no-such-skill"], requires_protocols=["no-such-protocol"],
    )
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")

    report = validate(fleet, _paths(fleet_dir))

    # Library-wide: no bot equips either integration.
    broken = [e for e in report.errors if "broken-sprocket" in e]
    assert len(broken) == 2, broken
    assert any("skill 'no-such-skill'" in e and "library/skills/" in e for e in broken)
    assert any(
        "protocol 'no-such-protocol'" in e and "library/protocols/" in e for e in broken
    )
    assert not [e for e in report.errors if "integrations/sprocket.md" in e]


def test_the_registry_keyframe_and_freshbox_see_what_an_integration_brings(fleet_dir):
    # The readers beside compose: the keyframe (what `bot show` prints) records
    # the required skills and protocol as equipment, and freshbox traces the
    # required skill's grants instead of reading them as orphaned.
    _equip_sprocket(fleet_dir)
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    paths = _paths(fleet_dir)
    bot = fleet.bots["lead"]
    assert "gadget" not in bot.skills and "gadget-incidents" not in bot.protocols

    eq = bot_payload(paths, fleet, bot, None)["equipment"]
    assert {"gadget", "widget"} <= set(eq["skills"])
    assert "gadget-incidents" in eq["protocols"]
    assert "sprocket" in eq["integrations"]

    orphans = [f for f in audit_bot(bot, fleet, paths) if f.kind == "orphan_grant"]
    assert not any("gadget-tool" in f.detail for f in orphans), orphans
    assert not any("Skill(gadget" in f.detail for f in orphans), orphans


# ---------------------------------------------------------------------------
# The real fleet-observability protocol brings the real fleet-pulse skill (#717)
# ---------------------------------------------------------------------------


@pytest.mark.pin("the fleet-pulse skill's headings", steps="the headings listed in the test itself")
def test_a_bot_composing_fleet_observability_gets_fleet_pulse(fleet_dir):
    """The protocol points at the fleet-pulse skill for its reference text, so it
    requires the skill: a manager and a bot that manages nobody each compose the
    real protocol, declare no skill, and still get the skill linked where the
    pointer names it, granted, and carrying the moved sections."""
    for rel in ("protocols/fleet-observability.md", "skills/fleet-pulse/SKILL.md"):
        dest = fleet_dir / "library" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((source_package().library / rel).read_bytes())
    install_real_template(fleet_dir)
    _no_skill_defaults(fleet_dir)
    for bot_id in ("lead", "worker-1"):
        _equip(fleet_dir, bot_id, protocols=["fleet-observability"])
    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    assert not any("fleet-pulse" in fleet.bots[b].skills for b in ("lead", "worker-1"))  # only required
    pointer = ".claude/skills/fleet-pulse/SKILL.md"
    for bot_id in ("lead", "worker-1"):
        bot_dir, allow, claude_md = _compose_lead(fleet_dir, bot_id)
        assert pointer in claude_md, bot_id
        skill = (bot_dir / pointer).read_text()
        for heading in ("### Event Schema", "### Reading Events", "### Configuration"):
            assert heading in skill, (bot_id, heading)
        assert "Skill(fleet-pulse)" in allow, bot_id
