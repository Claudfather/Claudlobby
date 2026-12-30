"""P2 (#644) — generalized permission union resolver.

The composed allow/deny list is a union over every equipped source, split by the
two grant semantics (F2):

- **additive ``tool_grants``** — integrations (already wired) *and now skills*
  (:func:`_resolve_skill_grants`) contribute allow-only patterns;
- **deny-capable ``permissions:{}``** — expertise (already wired) *and now
  guardrails* (:func:`_resolve_guardrail_permissions`) contribute allow + deny
  via the shared :class:`ExpertisePermissions` fold.

Both fold into the layered union in :func:`compose_settings_local`. Layer 0
sibling isolation denies Write/Edit as well as Read (R9). The legacy
``_resolve_mcp_permissions`` path is intentionally *not* touched here — its cut
is gated on #628 P7.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claudlobby.composer import (
    _resolve_guardrail_permissions,
    _resolve_skill_grants,
    compose_settings_local,
)
from claudlobby.config import BotConfig, FleetConfig, ConnectorEntry, ToolPermissionsConfig
from claudlobby.path_audit import ExternalDecl


def _setup(tmp_path: Path):
    root = tmp_path / "claudlobby"
    (root / "runtime" / "bots").mkdir(parents=True)
    from tests.package_fixtures import source_package
    from claudlobby.paths import Paths

    return root, Paths(root=root, fleet_dir=root, package=source_package())


def _write_skill(root: Path, name: str, fm: str = "") -> None:
    d = root / "library" / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\n{fm}---\n\n# {name}\n\nbody\n")


def _write_guardrail(root: Path, name: str, fm: str = "") -> None:
    path = root / "library" / "guardrails" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: {name}\n{fm}---\n\n# {name}\n\nbody\n")


def _write_integration(root: Path, name: str, fm: str = "") -> None:
    path = root / "library" / "integrations" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: {name}\n{fm}---\n\n# {name}\n\nbody\n")


def _write_mcp_fragment(root: Path, name: str, contract: dict) -> None:
    path = root / "library" / "mcp" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    server = {"command": "npx", "args": ["-y", f"{name}-mcp"]}
    path.write_text(json.dumps({"_permissions_contract": contract, name: server}))


def _grants(**lists: list[str]) -> str:
    """Frontmatter listing rules under ``tool_grants`` / ``ask_grants`` / ``deny_grants``."""
    return "".join(
        f"{key}:\n" + "".join(f'  - "{rule}"\n' for rule in rules)
        for key, rules in lists.items()
    )


def _bot(bot_id: str = "w", **kw) -> BotConfig:
    kw.setdefault("expertise", [])
    return BotConfig(bot_id=bot_id, name=bot_id, **kw)


def _single_bot_fleet(bot: BotConfig) -> FleetConfig:
    return FleetConfig(
        name="t", service_prefix="p", manager=bot.bot_id, bots={bot.bot_id: bot}
    )


# ── _resolve_skill_grants — additive tool_grants from equipped skills ──


class TestResolveSkillGrants:
    def test_flattens_equipped_skill_grants(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(
            root, "dispatch", 'tool_grants:\n  - "Bash(tmux *)"\n  - "mcp__github__*"\n'
        )
        bot = _bot(skills=["dispatch"])
        assert _resolve_skill_grants(bot.skills, paths) == ["Bash(tmux *)", "mcp__github__*"]

    def test_unions_across_skills(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "a", 'tool_grants:\n  - "Bash(git *)"\n')
        _write_skill(root, "b", 'tool_grants:\n  - "Read"\n')
        bot = _bot(skills=["a", "b"])
        assert _resolve_skill_grants(bot.skills, paths) == ["Bash(git *)", "Read"]

    def test_prose_skill_contributes_nothing(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "plain")
        bot = _bot(skills=["plain"])
        assert _resolve_skill_grants(bot.skills, paths) == []

    def test_folder_expansion_resolves_members(self, tmp_path):
        # ``pack/`` expands to every skill dir beneath it — grants must not be skipped.
        root, paths = _setup(tmp_path)
        _write_skill(root, "pack/one", 'tool_grants:\n  - "Bash(a *)"\n')
        _write_skill(root, "pack/two", 'tool_grants:\n  - "Bash(b *)"\n')
        bot = _bot(skills=["pack/"])
        grants = _resolve_skill_grants(bot.skills, paths)
        assert "Bash(a *)" in grants and "Bash(b *)" in grants

    def test_no_skills(self, tmp_path):
        _, paths = _setup(tmp_path)
        bot = _bot()
        assert _resolve_skill_grants(bot.skills, paths) == []


# ── _resolve_guardrail_permissions — deny-capable permissions:{} ──────


class TestResolveGuardrailPermissions:
    def test_deny_capable_block(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "no-write", "permissions:\n  deny: [Write, Edit]\n")
        bot = _bot(guardrails=["no-write"])
        allow, deny = _resolve_guardrail_permissions(bot, paths)
        assert deny == ["Write", "Edit"]
        assert allow == []

    def test_allow_and_deny(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "g", "permissions:\n  allow: [Read]\n  deny: [Bash]\n")
        bot = _bot(guardrails=["g"])
        allow, deny = _resolve_guardrail_permissions(bot, paths)
        assert allow == ["Read"]
        assert deny == ["Bash"]

    def test_the_shipped_monitor_denies_merging_through_every_github_server(self, tmp_path):
        # #3399, 1a: the App's server (`github-app`) and a plugin's server
        # merge too, and the deny named only `github`'s tool.
        _, paths = _setup(tmp_path)
        _allow, deny = _resolve_guardrail_permissions(_bot(guardrails=["monitor-read-only"]), paths)
        assert "mcp__github__merge_pull_request" in deny
        assert "mcp__github-app__merge_pull_request" in deny
        assert "mcp__plugin_github_github__merge_pull_request" in deny

    def test_prose_guardrail_contributes_nothing(self, tmp_path):
        # Snowflake SELECT-only stays prose (grammar can't express it).
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "snowflake-read-only")
        bot = _bot(guardrails=["snowflake-read-only"])
        assert _resolve_guardrail_permissions(bot, paths) == ([], [])

    def test_unions_and_deny_wins_within_merge(self, tmp_path):
        # One guardrail allows Bash, another denies it — deny wins in the merged set.
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "loose", "permissions:\n  allow: [Bash, Read]\n")
        _write_guardrail(root, "strict", "permissions:\n  deny: [Bash]\n")
        bot = _bot(guardrails=["loose", "strict"])
        allow, deny = _resolve_guardrail_permissions(bot, paths)
        assert "Bash" in deny
        assert "Bash" not in allow
        assert "Read" in allow

    def test_bash_allow_expands_to_pattern(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "g", 'permissions:\n  bash_allow: ["git status"]\n')
        bot = _bot(guardrails=["g"])
        allow, _ = _resolve_guardrail_permissions(bot, paths)
        assert "Bash(git status *)" in allow

    def test_folder_expansion_resolves_members(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "git/no-force", 'permissions:\n  deny: ["Bash(x *)"]\n')
        _write_guardrail(root, "git/no-clean", 'permissions:\n  deny: ["Bash(y *)"]\n')
        bot = _bot(guardrails=["git/"])
        _, deny = _resolve_guardrail_permissions(bot, paths)
        assert "Bash(x *)" in deny and "Bash(y *)" in deny

    def test_no_guardrails(self, tmp_path):
        _, paths = _setup(tmp_path)
        bot = _bot()
        assert _resolve_guardrail_permissions(bot, paths) == ([], [])


# ── compose_settings_local wiring (the union in situ) ─────────────────


class TestComposeWiresNewLayers:
    def _sibling_deny(self, tmp_path):
        root, paths = _setup(tmp_path)
        bots = {b: _bot(b) for b in ("bot-a", "bot-b")}
        fleet = FleetConfig(name="t", service_prefix="p", manager="bot-b", bots=bots)
        deny = compose_settings_local(bots["bot-a"], fleet, paths)["permissions"][
            "deny"
        ]
        return [d for d in deny if "bot-b" in d]

    def test_sibling_isolation_covers_read_and_edit(self, tmp_path):
        """R9 cross-bot isolation, now as two rules rather than three.

        Edit covers every file-editing tool, Write included — which is what the
        boot warning this used to provoke says in so many words.
        """
        sibling = self._sibling_deny(tmp_path)
        assert any(d.startswith("Read(") for d in sibling)
        assert any(d.startswith("Edit(") for d in sibling)

    def test_sibling_isolation_emits_no_write_rule(self, tmp_path):
        """#873: Claude Code ACCEPTS a Write(path) rule and never consults it.

        It warns about it once per sibling on every boot, so the rule bought
        nothing and cost N-1 warnings per bot per boot. Asserting its ABSENCE
        rather than deleting the old assertion, so a well-meaning re-add fails
        here instead of quietly restoring the noise.
        """
        assert not any(d.startswith("Write(") for d in self._sibling_deny(tmp_path))

    def test_sibling_rules_are_double_slash_absolute(self, tmp_path):
        """#1312: the whole control was inert without this.

        A single leading slash anchors at the SETTINGS SOURCE, not the filesystem
        root, so `Read(/abs/**)` names a directory that never exists and permits
        exactly what it claims to deny. Measured in a scratch project, with a
        no-rule control and the mechanism shown directly: `Read(/target/**)`
        BLOCKS `<project>/target/inside.txt`.

        This asserts the SHAPE of every emitted rule, not just that some rule
        exists — a rule with the wrong prefix is indistinguishable from a correct
        one at a glance, and that is exactly how 372 inert rules shipped.
        """
        sibling = self._sibling_deny(tmp_path)
        assert sibling, "fixture produced no sibling rules"
        for rule in sibling:
            body = rule[rule.index("(") + 1 : rule.rindex(")")]
            assert body.startswith("//"), f"{rule} is not absolute-anchored"
            assert not body.startswith("///"), rule

    def test_skill_grants_land_in_allow(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "dispatch", 'tool_grants:\n  - "Bash(tmux *)"\n')
        bot = _bot("solo", skills=["dispatch"])
        result = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        assert "Bash(tmux *)" in result["permissions"]["allow"]

    def test_guardrail_deny_lands_in_deny(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_guardrail(
            root,
            "no-force-push",
            'permissions:\n  deny: ["Bash(git push --force *)"]\n',
        )
        bot = _bot("solo", guardrails=["no-force-push"])
        result = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        assert "Bash(git push --force *)" in result["permissions"]["deny"]

    def test_guardrail_allow_lands_in_allow(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_guardrail(root, "reader", "permissions:\n  allow: [WebFetch]\n")
        bot = _bot("solo", guardrails=["reader"])
        result = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        assert "WebFetch" in result["permissions"]["allow"]

    def test_guardrail_deny_and_skill_grant_both_emitted(self, tmp_path):
        # A skill grants Bash(git *); a guardrail denies force-push. Both are emitted;
        # CC resolves deny-wins at runtime. Compose keeps the allow and the deny.
        root, paths = _setup(tmp_path)
        _write_skill(root, "gitter", 'tool_grants:\n  - "Bash(git *)"\n')
        _write_guardrail(
            root, "no-force", 'permissions:\n  deny: ["Bash(git push --force *)"]\n'
        )
        bot = _bot("solo", skills=["gitter"], guardrails=["no-force"])
        result = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        assert "Bash(git *)" in result["permissions"]["allow"]
        assert "Bash(git push --force *)" in result["permissions"]["deny"]

    def test_legacy_mcp_path_untouched(self, tmp_path):
        # #628 P7 gate: the new resolvers must not disturb the legacy MCP grant path.
        import claudlobby.composer as composer

        assert hasattr(composer, "_resolve_mcp_permissions")


# ── ask_grants and deny_grants (#2476) ────────────────────────────────


class TestComposeAskAndDenyGrants:
    """A skill or an integration lists ``ask_grants`` and ``deny_grants`` beside ``tool_grants``.

    An ask rule lands in ``permissions.ask``, where it prompts in every permission
    mode and no allow rule outranks it. The fleet drops one by naming the same
    string, exactly, under ``tool_permissions.allow``. A deny rule is appended to
    ``permissions.deny`` and nothing removes it.
    """

    READ = "Bash(probe.sh status *)"
    ASK = "Bash(probe.sh write *)"
    DENY = "Bash(probe.sh raw *)"

    @staticmethod
    def _compose(paths, **bot_kw):
        bot = _bot("solo", **bot_kw)
        return compose_settings_local(bot, _single_bot_fleet(bot), paths)["permissions"]

    def test_skill_ask_grants_land_in_ask_and_not_in_allow(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(
            root, "probe", _grants(tool_grants=[self.READ], ask_grants=[self.ASK])
        )
        permissions = self._compose(paths, skills=["probe"])
        assert permissions["ask"] == [self.ASK]
        assert self.READ in permissions["allow"]
        assert self.ASK not in permissions["allow"]

    def test_a_fleet_allow_naming_the_ask_rule_exactly_grants_it(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "probe", _grants(ask_grants=[self.ASK]))
        permissions = self._compose(
            paths,
            skills=["probe"],
            tool_permissions=ToolPermissionsConfig(allow=[self.ASK]),
        )
        assert "ask" not in permissions
        assert permissions["allow"].count(self.ASK) == 1

    def test_a_broader_fleet_allow_leaves_the_rule_asked(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "probe", _grants(ask_grants=[self.ASK]))
        permissions = self._compose(
            paths,
            skills=["probe"],
            tool_permissions=ToolPermissionsConfig(allow=["Bash(probe.sh *)"]),
        )
        assert permissions["ask"] == [self.ASK]
        assert "Bash(probe.sh *)" in permissions["allow"]  # the broader rule is live
        assert self.ASK not in permissions["allow"]

    def test_another_skills_tool_grant_of_the_rule_leaves_it_asked(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "asker", _grants(ask_grants=[self.ASK]))
        _write_skill(root, "granter", _grants(tool_grants=[self.ASK]))
        permissions = self._compose(paths, skills=["asker", "granter"])
        assert permissions["ask"] == [self.ASK]
        assert self.ASK in permissions["allow"]  # in both lists; Claude Code asks

    def test_skill_deny_grants_land_in_deny_and_in_no_other_list(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(
            root,
            "probe",
            _grants(
                tool_grants=[self.READ], ask_grants=[self.ASK], deny_grants=[self.DENY]
            ),
        )
        permissions = self._compose(paths, skills=["probe"])
        assert permissions["deny"].count(self.DENY) == 1
        assert self.ASK not in permissions["deny"]
        assert permissions["ask"] == [self.ASK]
        assert self.DENY not in permissions["allow"]

    def test_a_fleet_allow_naming_a_denied_rule_does_not_remove_it(self, tmp_path):
        # Both are emitted; Claude Code lets the deny win at run time.
        root, paths = _setup(tmp_path)
        _write_skill(root, "probe", _grants(deny_grants=[self.DENY]))
        permissions = self._compose(
            paths,
            skills=["probe"],
            tool_permissions=ToolPermissionsConfig(allow=[self.DENY]),
        )
        assert permissions["deny"].count(self.DENY) == 1
        assert self.DENY in permissions["allow"]

    def test_an_integrations_ask_and_deny_grants_land_in_ask_and_deny(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_integration(
            root, "probe-cli", _grants(ask_grants=[self.ASK], deny_grants=[self.DENY])
        )
        permissions = self._compose(paths, connectors=[ConnectorEntry("probe-cli")])
        assert permissions["ask"] == [self.ASK]
        assert permissions["deny"].count(self.DENY) == 1
        assert self.ASK not in permissions["deny"]
        assert self.DENY not in permissions["allow"]

    def test_an_integrations_mcp_ask_and_deny_rules_name_each_instance(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_integration(
            root,
            "ledger",
            _grants(
                ask_grants=["mcp__ledger__post_entry", "Bash(ledger-cli post *)"],
                deny_grants=["mcp__ledger__delete_entry"],
            ),
        )
        permissions = self._compose(
            paths, connectors=[ConnectorEntry(name="ledger", instances=["prod", "staging"])]
        )
        # An mcp rule becomes one rule per server instance; any other rule stays as written.
        assert permissions["ask"] == [
            "mcp__ledger-prod__post_entry",
            "mcp__ledger-staging__post_entry",
            "Bash(ledger-cli post *)",
        ]
        assert [r for r in permissions["deny"] if r.startswith("mcp__ledger")] == [
            "mcp__ledger-prod__delete_entry",
            "mcp__ledger-staging__delete_entry",
        ]

    def test_the_read_only_contract_does_not_refuse_ask_or_deny_rules_for_writes(
        self, tmp_path
    ):
        reads, writes = ["get_entry", "list_entries"], ["delete_entry", "post_entry"]
        contract = {"tools": reads + writes, "read_only_tools": reads}
        mirror = [f"mcp__ledger__{tool}" for tool in reads]
        server = [ConnectorEntry(name="ledger", instances=["prod"])]

        root, paths = _setup(tmp_path / "ask-and-deny")
        _write_mcp_fragment(root, "ledger", contract)
        _write_integration(
            root,
            "ledger",
            _grants(
                tool_grants=mirror,
                ask_grants=["mcp__ledger__post_entry"],
                deny_grants=["mcp__ledger__delete_entry"],
            ),
        )
        permissions = self._compose(paths, connectors=server)
        assert permissions["ask"] == ["mcp__ledger-prod__post_entry"]
        assert "mcp__ledger-prod__delete_entry" in permissions["deny"]
        # The writes are named to ask about and to refuse, and are still not allowed.
        assert [p for p in permissions["allow"] if p.startswith("mcp__ledger")] == [
            "mcp__ledger-prod__get_entry",
            "mcp__ledger-prod__list_entries",
        ]

        # Control: the contract is in force in this fixture. The same write tool
        # named as a tool_grant is refused.
        root, paths = _setup(tmp_path / "tool-grant")
        _write_mcp_fragment(root, "ledger", contract)
        _write_integration(
            root,
            "ledger",
            _grants(tool_grants=[*mirror, "mcp__ledger__post_entry"]),
        )
        with pytest.raises(ValueError, match="post_entry"):
            self._compose(paths, connectors=server)

    def test_ask_sits_between_deny_and_allow_and_only_when_a_rule_survives(
        self, tmp_path
    ):
        root, paths = _setup(tmp_path)
        _write_skill(root, "plain", _grants(tool_grants=[self.READ]))
        _write_skill(
            root, "asking", _grants(tool_grants=[self.READ], ask_grants=[self.ASK])
        )
        assert list(self._compose(paths, skills=["plain"])) == ["deny", "allow"]
        assert list(self._compose(paths, skills=["asking"])) == ["deny", "ask", "allow"]
        # A fleet grant that leaves no ask rule leaves no ask key either.
        granted = self._compose(
            paths,
            skills=["asking"],
            tool_permissions=ToolPermissionsConfig(allow=[self.ASK]),
        )
        assert list(granted) == ["deny", "allow"]

    def test_an_ask_rule_with_a_raw_absolute_path_is_refused(self, tmp_path):
        # The same L1 guard as an allow grant (#702), through the same error.
        root, paths = _setup(tmp_path)
        _write_skill(root, "pathy", _grants(ask_grants=["Read(/Users/x/secret)"]))
        with pytest.raises(ValueError, match="grant path: /Users/x/secret"):
            self._compose(paths, skills=["pathy"])

    def test_an_ask_rule_with_a_declared_absolute_path_is_kept(self, tmp_path):
        root, paths = _setup(tmp_path)
        _write_skill(root, "pathy", _grants(ask_grants=["Bash(/opt/tool/bin *)"]))
        permissions = self._compose(
            paths,
            skills=["pathy"],
            external_paths=[ExternalDecl(path="/opt/tool/**", purpose="tool tree")],
        )
        assert permissions["ask"] == ["Bash(/opt/tool/bin *)"]
