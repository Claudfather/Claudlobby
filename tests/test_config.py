"""Tests for config.py — _coerce_bot defaults and fleet loading."""

from __future__ import annotations

import logging
from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from claudlobby.config import (
    DEFAULT_MARKETPLACES,
    DEFAULT_PLUGINS,
    AutonomousRunnerBypass,
    AutonomousRunnerConfig,
    AutonomousRunnerPicker,
    FleetConfig,
    _coerce_bot,
    _coerce_plugins,
    load_fleet,
)
from claudlobby.path_audit import ExternalDecl


class TestFleetManager:
    @staticmethod
    def _raw():
        return {
            "name": "manager-contract",
            "manager": "lead",
            "bots": {
                "lead": {"expertise": ["orchestration"], "manages": ["worker"]},
                "worker": {"expertise": ["software-engineering"]},
                "coordinator": {
                    "expertise": ["orchestration"],
                    "manages": ["other-fleet-manager"],
                },
            },
            "teams": {"engineering": {"manager": "lead", "workers": ["worker"]}},
        }

    @staticmethod
    def _load(tmp_path, raw):
        manifest = tmp_path / "fleet.yaml"
        manifest.write_text(yaml.safe_dump({"fleet": raw}))
        return load_fleet(manifest)[0]

    def test_missing_manager_is_not_inferred_from_teams_or_manages(self, tmp_path):
        raw = self._raw()
        del raw["manager"]
        with pytest.raises(ValueError, match="fleet.manager is required"):
            self._load(tmp_path, raw)

    @pytest.mark.parametrize("manager", [None, "", " ", True, 42, ["lead"], {}, "missing"])
    def test_manager_must_name_one_existing_local_bot(self, tmp_path, manager):
        raw = self._raw()
        raw["manager"] = manager
        with pytest.raises(ValueError, match="fleet.manager"):
            self._load(tmp_path, raw)

    def test_team_cannot_introduce_a_competing_manager(self, tmp_path):
        raw = self._raw()
        raw["teams"]["engineering"]["manager"] = "coordinator"
        with pytest.raises(ValueError, match="must match fleet.manager 'lead'"):
            self._load(tmp_path, raw)

    def test_direct_model_construction_also_rejects_an_absent_manager(self):
        with pytest.raises(ValueError, match="not in fleet.bots"):
            FleetConfig(name="manager-contract", service_prefix="test", manager="missing")

    def test_reporting_metadata_does_not_grant_fleet_task_ownership(self, tmp_path):
        fleet = self._load(tmp_path, self._raw())
        assert fleet.manager == "lead"
        assert fleet.manager_bots() == {"lead"}
        assert fleet.leaf_manager_bots() == {"lead"}
        assert fleet.bots["coordinator"].manages == ["other-fleet-manager"]

    def test_local_workers_need_no_redundant_team_or_reporting_edges(self, tmp_path):
        raw = self._raw()
        del raw["teams"]
        del raw["bots"]["lead"]["manages"]
        fleet = self._load(tmp_path, raw)
        assert fleet.manager_bots() == fleet.leaf_manager_bots() == {"lead"}

    def test_singleton_cross_fleet_coordinator_is_not_a_leaf_manager(self, tmp_path):
        raw = self._raw()
        raw["manager"] = "coordinator"
        raw["bots"] = {"coordinator": raw["bots"]["coordinator"]}
        del raw["teams"]
        fleet = self._load(tmp_path, raw)
        assert fleet.manager_bots() == {"coordinator"}
        assert fleet.leaf_manager_bots() == set()

    @pytest.mark.parametrize("template", [
        "fleet.yaml.seed", "fleet.yaml.example",
        "examples/teams/revenue-web-app/fleet.yaml",
    ])
    def test_cold_fleet_templates_declare_a_local_manager(self, template):
        fleet, _ = load_fleet(Path(__file__).resolve().parents[1] / template)
        assert fleet.manager in fleet.bots


class TestRemoteControlRoleDefault:
    """remote_control left unset follows the bot's role (#2325): on for the
    fleet manager, off for every other bot, a bot that `manages` another
    fleet's manager included. An explicit value on the bot or in the fleet's
    `defaults:` wins in either direction."""

    @staticmethod
    def _flags(fleet):
        return {name: bot.remote_control for name, bot in fleet.bots.items()}

    def test_the_manager_is_on_and_every_other_bot_off(self, tmp_path):
        fleet = TestFleetManager._load(tmp_path, TestFleetManager._raw())
        assert self._flags(fleet) == {"lead": True, "worker": False, "coordinator": False}

    @pytest.mark.parametrize(("bot", "value"), [("worker", True), ("lead", False)])
    def test_an_explicit_bot_value_wins_either_way(self, tmp_path, bot, value):
        raw = TestFleetManager._raw()
        raw["bots"][bot]["remote_control"] = value
        assert TestFleetManager._load(tmp_path, raw).bots[bot].remote_control is value

    @pytest.mark.parametrize("value", [True, False])
    def test_a_fleet_default_wins_over_the_role_either_way(self, tmp_path, value):
        raw = TestFleetManager._raw()
        raw["defaults"] = {"remote_control": value}
        fleet = TestFleetManager._load(tmp_path, raw)
        assert set(self._flags(fleet).values()) == {value}

    def test_a_fleet_default_of_false_with_the_manager_set_true(self, tmp_path):
        raw = TestFleetManager._raw()
        raw["defaults"] = {"remote_control": False}
        raw["bots"]["lead"]["remote_control"] = True
        fleet = TestFleetManager._load(tmp_path, raw)
        assert self._flags(fleet) == {"lead": True, "worker": False, "coordinator": False}

    def test_a_fleet_built_in_code_gets_the_role_default_too(self):
        from claudlobby.config import BotConfig, FleetConfig

        bots = {name: BotConfig(bot_id=name, name=name, expertise=["x"])
                for name in ("lead", "worker")}
        bots["pinned"] = BotConfig(bot_id="pinned", name="pinned", expertise=["x"],
                                   remote_control=True)
        fleet = FleetConfig(name="f", service_prefix="com.f", manager="lead", bots=bots)
        assert self._flags(fleet) == {"lead": True, "worker": False, "pinned": True}


class TestCoercePlugins:
    def test_startup_policy_defaults_and_verify_existing(self):
        assert _coerce_plugins(None).startup_policy == "manage"
        result = _coerce_plugins({"startup_policy": "verify-existing"})
        assert result.startup_policy == "verify-existing"
        assert result.required == DEFAULT_PLUGINS

    def test_unknown_startup_policy_refuses(self):
        with pytest.raises(ValueError, match="plugins.startup_policy"):
            _coerce_plugins({"startup_policy": "skip"})

    def test_defaults_applied_when_no_plugins_section(self):
        result = _coerce_plugins(None)
        assert result.required == DEFAULT_PLUGINS
        assert result.marketplaces == DEFAULT_MARKETPLACES
        assert result.include_defaults is True

    def test_defaults_applied_when_empty(self):
        result = _coerce_plugins({})
        assert result.required == DEFAULT_PLUGINS
        assert result.marketplaces == DEFAULT_MARKETPLACES

    def test_superpowers_and_official_marketplace_are_defaults(self):
        # Fresh-box hardening (G5): superpowers + its marketplace ship as
        # built-in defaults so cold start restores the process skills, not
        # only claudna.
        result = _coerce_plugins(None)
        assert "superpowers@claude-plugins-official" in result.required
        assert result.marketplaces["claude-plugins-official"] == {
            "source": {"source": "github", "repo": "anthropics/claude-plugins-official"}
        }

    def test_additional_merges_with_defaults(self):
        result = _coerce_plugins({"additional": ["telegram@claude-plugins-official"]})
        assert result.required == [
            "claudna@Claudfather",
            "superpowers@claude-plugins-official",
            "telegram@claude-plugins-official",
        ]
        assert "Claudfather" in result.marketplaces

    def test_additional_dedup_with_defaults(self):
        result = _coerce_plugins({"additional": ["claudna@Claudfather"]})
        assert result.required == [
            "claudna@Claudfather",
            "superpowers@claude-plugins-official",
        ]
        assert result.required.count("claudna@Claudfather") == 1

    def test_include_defaults_false(self):
        result = _coerce_plugins({"include_defaults": False})
        assert result.required == []
        assert result.marketplaces == {}
        assert result.include_defaults is False

    def test_include_defaults_false_with_additional(self):
        result = _coerce_plugins(
            {
                "include_defaults": False,
                "additional": ["telegram@claude-plugins-official"],
            }
        )
        assert result.required == ["telegram@claude-plugins-official"]
        assert result.marketplaces == {}

    def test_custom_marketplace_merges_with_defaults(self):
        result = _coerce_plugins(
            {
                "marketplaces": {
                    "MyMarket": {"source": {"source": "github", "repo": "Org/Repo"}},
                },
            }
        )
        assert "Claudfather" in result.marketplaces
        assert "MyMarket" in result.marketplaces

    def test_custom_marketplace_overrides_default(self):
        custom = {"source": {"source": "github", "repo": "Fork/clauDNA"}}
        result = _coerce_plugins(
            {
                "marketplaces": {"Claudfather": custom},
            }
        )
        assert result.marketplaces["Claudfather"] == custom

    def test_deprecated_required_key_treated_as_additional(self, caplog):
        result = _coerce_plugins({"required": ["telegram@claude-plugins-official"]})
        assert "telegram@claude-plugins-official" in result.required
        assert "claudna@Claudfather" in result.required  # defaults still present
        assert "deprecated" in caplog.text


class TestCoerceBot:
    def test_minimal_bot(self):
        bot = _coerce_bot("test", {"expertise": ["software-engineering"]}, {})
        assert bot.name == "test"
        assert bot.expertise == ["software-engineering"]
        assert bot.account == "default"
        assert bot.model is None
        # Unset stays unset here: FleetConfig applies the role default.
        assert bot.remote_control is None
        # Conservative default: a bot that opts into nothing is NOT dangerous —
        # the composer turns this (no permission_mode + no skip) into acceptEdits.
        assert bot.dangerously_skip_permissions is False
        assert bot.permission_mode is None
        assert bot.prompt_suggestions is False
        assert bot.disable_nonessential_traffic is True
        assert bot.spinner_tips_enabled is False
        assert bot.preferred_notif_channel == "notifications_disabled"
        assert bot.prefers_reduced_motion is True
        assert bot.channels == ["plugin:telegram@claude-plugins-official"]
        assert bot.connectors == []
        assert bot.skills == []
        assert bot.guardrails == []

    def test_headless_config_defaults_overridable(self):
        """The 4 headless config defaults are fleet.yaml-overridable per bot."""
        # Per-bot value wins.
        bot = _coerce_bot(
            "t",
            {
                "expertise": ["eng"],
                "disable_nonessential_traffic": False,
                "spinner_tips_enabled": True,
                "preferred_notif_channel": "iterm2",
                "prefers_reduced_motion": False,
            },
            {},
        )
        assert bot.disable_nonessential_traffic is False
        assert bot.spinner_tips_enabled is True
        assert bot.preferred_notif_channel == "iterm2"
        assert bot.prefers_reduced_motion is False

    def test_headless_config_defaults_from_fleet(self):
        """Fleet defaults apply when the bot is silent; unset falls back to headless default."""
        bot = _coerce_bot(
            "t",
            {"expertise": ["eng"]},
            {
                "prefers_reduced_motion": False,
                "preferred_notif_channel": "terminal_bell",
            },
        )
        assert bot.prefers_reduced_motion is False
        assert bot.preferred_notif_channel == "terminal_bell"
        assert bot.disable_nonessential_traffic is True  # unset → headless default

    def test_agent_cli_defaults_to_claude_and_follows_bot_over_defaults(self):
        """#2145: `agent_cli` is an inherited scalar with a built-in `claude`. An
        explicit bot-level null reads as `claude`, never None — the composer always
        needs a string to write into bot.conf."""
        assert _coerce_bot("t", {"expertise": ["eng"]}, {}).agent_cli == "claude"
        assert _coerce_bot("t", {"expertise": ["eng"]}, {"agent_cli": "codex"}).agent_cli == "codex"
        bot = _coerce_bot("t", {"expertise": ["eng"], "agent_cli": "claude"}, {"agent_cli": "codex"})
        assert bot.agent_cli == "claude"
        bot = _coerce_bot("t", {"expertise": ["eng"], "agent_cli": None}, {"agent_cli": "codex"})
        assert bot.agent_cli == "claude"

    def test_agent_cli_rejects_unknown_values(self):
        with pytest.raises(ValueError, match=r"Invalid agent_cli 'code'.*Did you mean 'codex'"):
            _coerce_bot("t", {"expertise": ["eng"], "agent_cli": "code"}, {})
        with pytest.raises(ValueError, match="Invalid agent_cli"):
            _coerce_bot("t", {"expertise": ["eng"], "agent_cli": 1}, {})
        # Only null reads as the default: a falsy value is checked like any other,
        # never quietly taken for claude.
        for falsy in ("", 0, False):
            with pytest.raises(ValueError, match="Invalid agent_cli"):
                _coerce_bot("t", {"expertise": ["eng"], "agent_cli": falsy}, {})
            with pytest.raises(ValueError, match="Invalid agent_cli"):
                _coerce_bot("t", {"expertise": ["eng"]}, {"agent_cli": falsy})

    def test_a_leftover_runtime_key_is_recorded_not_read(self):
        """#2145 Q1: `runtime:` is the draft spelling of `agent_cli:`. It never sets
        the agent CLI; the bot carries it so `validate` can say so."""
        bot = _coerce_bot("t", {"expertise": ["eng"], "runtime": "codex"}, {"runtime": "codex"})
        assert bot.agent_cli == "claude"
        assert bot.retired_keys == {"runtime": "codex"}
        assert _coerce_bot("t", {"expertise": ["eng"]}, {"runtime": "codex"}).retired_keys == {}

    def test_skip_permission_prompts_default_true(self):
        """G6: both first-run consent skip-flags default True (skip the prompt) so a
        headless bot never hangs on the first-run permission prompt."""
        bot = _coerce_bot("t", {"expertise": ["eng"]}, {})
        assert bot.skip_auto_permission_prompt is True
        assert bot.skip_dangerous_mode_permission_prompt is True

    def test_skip_permission_prompts_overridable(self):
        """Both skip-flags are fleet-default-able and per-bot-overridable to False."""
        # Per-bot value wins.
        bot = _coerce_bot(
            "t",
            {
                "expertise": ["eng"],
                "skip_auto_permission_prompt": False,
                "skip_dangerous_mode_permission_prompt": False,
            },
            {},
        )
        assert bot.skip_auto_permission_prompt is False
        assert bot.skip_dangerous_mode_permission_prompt is False
        # Fleet default applies when the bot is silent.
        bot2 = _coerce_bot(
            "t",
            {"expertise": ["eng"]},
            {
                "skip_auto_permission_prompt": False,
                "skip_dangerous_mode_permission_prompt": False,
            },
        )
        assert bot2.skip_auto_permission_prompt is False
        assert bot2.skip_dangerous_mode_permission_prompt is False

    def test_defaults_merge(self):
        defaults = {
            "model": "opus",
            "guardrails": ["no-push-main"],
            "protocols": ["report-back"],
        }
        bot = _coerce_bot("test", {"expertise": ["eng"]}, defaults)
        assert bot.model == "opus"
        assert bot.guardrails == ["no-push-main"]
        assert bot.protocols == ["report-back"]

    def test_bot_overrides_defaults(self):
        defaults = {"model": "sonnet"}
        raw = {"expertise": ["eng"], "model": "opus"}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.model == "opus"

    def test_expertise_from_list(self):
        bot = _coerce_bot("test", {"expertise": ["a", "b"]}, {})
        assert bot.expertise == ["a", "b"]

    def test_expertise_from_string(self):
        bot = _coerce_bot("test", {"expertise": "solo"}, {})
        assert bot.expertise == ["solo"]

    def test_missing_expertise_raises(self):
        with pytest.raises(ValueError, match="missing required field 'expertise'"):
            _coerce_bot("test", {}, {})

    def test_deprecated_persona_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="claudlobby.config"):
            bot = _coerce_bot("test", {"persona": "old-role"}, {})
        assert bot.expertise == ["old-role"]
        assert "deprecated" in caplog.text

    def test_telegram_config(self):
        raw = {
            "expertise": ["eng"],
            "telegram": {
                "handle": "my_bot",
                "token_env": "MY_TOKEN",
                "require_mention": False,
                "chat_id": "-100123",
            },
        }
        bot = _coerce_bot("test", raw, {})
        assert bot.telegram.handle == "my_bot"
        assert bot.telegram.token_env == "MY_TOKEN"
        assert bot.telegram.require_mention is False
        assert bot.telegram.chat_id == "-100123"

    def test_telegram_defaults_merge(self):
        defaults = {"telegram": {"token_env": "FLEET_TOKEN", "require_mention": True}}
        raw = {
            "expertise": ["eng"],
            "telegram": {"handle": "my_bot", "require_mention": False},
        }
        bot = _coerce_bot("test", raw, defaults)
        assert bot.telegram.handle == "my_bot"
        assert bot.telegram.token_env == "FLEET_TOKEN"  # inherited from defaults
        assert bot.telegram.require_mention is False  # bot override wins

    def test_telegram_defaults_only(self):
        defaults = {"telegram": {"token_env": "FLEET_TOKEN"}}
        raw = {"expertise": ["eng"], "telegram": {"handle": "bot1"}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.telegram.token_env == "FLEET_TOKEN"
        assert bot.telegram.handle == "bot1"

    def test_lists_dedup(self):
        defaults = {"guardrails": ["a", "b"]}
        raw = {"expertise": ["eng"], "guardrails": ["b", "c"]}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.guardrails == ["a", "b", "c"]

    def test_permissions_from_bot(self):
        raw = {"expertise": ["eng"], "permissions": ["read-only-db", "no-delete"]}
        bot = _coerce_bot("test", raw, {})
        assert bot.permissions == ["read-only-db", "no-delete"]

    def test_permissions_merge_with_defaults(self):
        defaults = {"permissions": ["read-only-db"]}
        raw = {"expertise": ["eng"], "permissions": ["no-delete"]}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.permissions == ["read-only-db", "no-delete"]

    def test_permissions_default_empty(self):
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.permissions == []

    def test_bot_id_defaults_to_key(self):
        bot = _coerce_bot("worker-2", {"expertise": ["eng"]}, {})
        assert bot.bot_id == "worker-2"
        assert bot.name == "worker-2"

    def test_bot_id_with_custom_name(self):
        bot = _coerce_bot("worker-2", {"expertise": ["eng"], "name": "Worker-2"}, {})
        assert bot.bot_id == "worker-2"
        assert bot.name == "Worker-2"

    def test_role(self):
        bot = _coerce_bot("worker", {"expertise": ["eng"], "role": " reviewer "}, {"role": "lead"})
        assert bot.role == "reviewer"
        # A bot's own line only: a role in `defaults:` would name every bot alike.
        assert _coerce_bot("worker", {"expertise": ["eng"]}, {"role": "lead"}).role is None
        assert _coerce_bot("worker", {"expertise": ["eng"], "role": ""}, {}).role is None

    def test_an_unset_role_follows_the_fleet_manager(self):
        bots = {name: _coerce_bot(name, {"expertise": ["eng"], **extra}, {})
                for name, extra in (("lead", {}), ("w", {}), ("r", {"role": "reviewer"}))}
        FleetConfig(name="f", service_prefix="com.f", manager="lead", bots=bots)
        assert {name: bot.role for name, bot in bots.items()} == {"lead": "manager", "w": "worker", "r": "reviewer"}

    @pytest.mark.parametrize("role", [["reviewer"], 7, "reviewer\n<!-- x -->"])
    def test_role_must_be_one_line_of_text(self, role):
        with pytest.raises(ValueError, match="bot 'worker': role"):
            _coerce_bot("worker", {"expertise": ["eng"], "role": role}, {})

    def test_a_shown_name_takes_any_script(self):
        for name in ("Zoë", "李雷", "Team\u00a0Lead 👩\u200d💻", "نرم\u200cافزار", "x" * 40):
            assert _coerce_bot("worker", {"expertise": ["eng"], "display_name": f" {name} "}, {}).display_name == name
        # Its own line only, and `name` keeps its meaning.
        bot = _coerce_bot("worker", {"expertise": ["eng"]}, {"display_name": "Everybody"})
        assert (bot.display_name, bot.name) == (None, "worker")

    @pytest.mark.parametrize("name", ["", "  ", 7, ["Zoë"], "x" * 41, "Zoë\nLead", "Zo\u202eë", "Zo\u200bë",
                                      "Zoë\u200c", "\u3164", "\u2800", "\u200d\ufe0f", "\u0301", "Zoë\U000e0041"])
    def test_a_shown_name_is_one_line_that_can_be_seen(self, name):
        with pytest.raises(ValueError, match="bot 'worker': display_name"):
            _coerce_bot("worker", {"expertise": ["eng"], "display_name": name}, {})

    def test_what_a_bot_was_made_from(self):
        assert _coerce_bot("worker", {"expertise": ["eng"], "made_from": "cast.kay"}, {}).made_from == "cast.kay"
        assert _coerce_bot("worker", {"expertise": ["eng"]}, {"made_from": "cast.kay"}).made_from is None

    @pytest.mark.parametrize("mark", ["", "Cast.kay", "../kay", "cast kay", "kay\n", "x" * 41, 7, ["cast.kay"]])
    def test_a_mark_has_one_form(self, mark):
        with pytest.raises(ValueError, match="bot 'worker': made_from"):
            _coerce_bot("worker", {"expertise": ["eng"], "made_from": mark}, {})

    def test_reports_to(self):
        bot = _coerce_bot("worker", {"expertise": ["eng"], "reports_to": "lead"}, {})
        assert bot.reports_to == "lead"

    def test_manages(self):
        bot = _coerce_bot("lead", {"expertise": ["eng"], "manages": ["w1", "w2"]}, {})
        assert bot.manages == ["w1", "w2"]

    def test_manages_from_string(self):
        bot = _coerce_bot("lead", {"expertise": ["eng"], "manages": "w1"}, {})
        assert bot.manages == ["w1"]

    def test_reports_to_and_manages_default_none(self):
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.reports_to is None
        assert bot.manages is None

    def test_tool_permissions_default_empty(self):
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.tool_permissions.deny == []
        assert bot.tool_permissions.allow == []

    def test_tool_permissions_deny_list(self):
        raw = {"expertise": ["eng"], "tool_permissions": {"deny": ["Write", "Edit"]}}
        bot = _coerce_bot("test", raw, {})
        assert bot.tool_permissions.deny == ["Write", "Edit"]
        assert bot.tool_permissions.allow == []

    def test_tool_permissions_allow_list(self):
        raw = {"expertise": ["eng"], "tool_permissions": {"allow": ["Read", "Grep"]}}
        bot = _coerce_bot("test", raw, {})
        assert bot.tool_permissions.allow == ["Read", "Grep"]

    def test_tool_permissions_deny_and_allow(self):
        raw = {
            "expertise": ["eng"],
            "tool_permissions": {"deny": ["Write"], "allow": ["Read"]},
        }
        bot = _coerce_bot("test", raw, {})
        assert bot.tool_permissions.deny == ["Write"]
        assert bot.tool_permissions.allow == ["Read"]

    def test_tool_permissions_merge_with_defaults(self):
        defaults = {"tool_permissions": {"deny": ["Write"]}}
        raw = {"expertise": ["eng"], "tool_permissions": {"deny": ["Edit"]}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.tool_permissions.deny == ["Write", "Edit"]

    def test_tool_permissions_merge_dedup(self):
        defaults = {"tool_permissions": {"deny": ["Write", "Edit"]}}
        raw = {
            "expertise": ["eng"],
            "tool_permissions": {"deny": ["Edit", "NotebookEdit"]},
        }
        bot = _coerce_bot("test", raw, defaults)
        assert bot.tool_permissions.deny == ["Write", "Edit", "NotebookEdit"]

    def test_legacy_tools_key_raises(self):
        raw = {"expertise": ["eng"], "tools": {"deny": ["Write"]}}
        with pytest.raises(ValueError, match="tool_permissions"):
            _coerce_bot("test", raw, {})

    def test_legacy_tools_key_in_defaults_raises(self):
        defaults = {"tools": {"deny": ["Write"]}}
        with pytest.raises(ValueError, match="tool_permissions"):
            _coerce_bot("test", {"expertise": ["eng"]}, defaults)

    def test_model_strategy_full(self):
        raw = {
            "expertise": ["eng"],
            "model_strategy": {
                "base": "sonnet",
                "escalate_to": "opus",
                "escalate_when": ">5 files",
                "compact_when": ">50% context",
                "explore": "haiku",
                "plan": "sonnet",
            },
        }
        bot = _coerce_bot("test", raw, {})
        assert bot.model_strategy is not None
        assert bot.model_strategy.base == "sonnet"
        assert bot.model_strategy.escalate_to == "opus"
        assert bot.model_strategy.escalate_when == ">5 files"
        assert bot.model_strategy.compact_when == ">50% context"
        assert bot.model_strategy.raw["explore"] == "haiku"
        assert bot.model_strategy.raw["plan"] == "sonnet"

    def test_model_strategy_none_by_default(self):
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.model_strategy is None

    def test_model_strategy_from_defaults(self):
        defaults = {
            "model_strategy": {"base": "sonnet", "escalate_to": "opus"},
        }
        bot = _coerce_bot("test", {"expertise": ["eng"]}, defaults)
        assert bot.model_strategy is not None
        assert bot.model_strategy.base == "sonnet"
        assert bot.model_strategy.escalate_to == "opus"


class TestCoerceBotSecretFiles:
    """secret_files: ENV_VAR → fleet-relative secret-file path (composed onto
    FLEET_ROOT). Parsed like mounts — bot raw over fleet defaults."""

    def test_secret_files_parsed_from_raw(self):
        bot = _coerce_bot(
            "worker",
            {
                "expertise": ["eng"],
                "secret_files": {"GA4_SA_KEY_PATH": ".secrets/ga4.json"},
            },
            {},
        )
        assert bot.secret_files == {"GA4_SA_KEY_PATH": ".secrets/ga4.json"}

    def test_secret_files_default_empty(self):
        bot = _coerce_bot("worker", {"expertise": ["eng"]}, {})
        assert bot.secret_files == {}

    def test_secret_files_merges_defaults(self):
        bot = _coerce_bot(
            "worker",
            {
                "expertise": ["eng"],
                "secret_files": {"GSC_SA_KEY_PATH": ".secrets/gsc.json"},
            },
            {"secret_files": {"GA4_SA_KEY_PATH": ".secrets/ga4.json"}},
        )
        assert bot.secret_files == {
            "GA4_SA_KEY_PATH": ".secrets/ga4.json",
            "GSC_SA_KEY_PATH": ".secrets/gsc.json",
        }


class TestCoerceBotExternalPaths:
    """external_paths: {path, purpose} declarations blessing absolute paths
    outside the fleet overlay. Merged fleet defaults ∪ bot, then validated and
    hardened at coerce (the L1 source guard, #702) — a bad shape fails loudly
    at parse, never silently over-grants."""

    def test_external_paths_parsed_from_raw(self):
        bot = _coerce_bot(
            "worker",
            {
                "expertise": ["eng"],
                "external_paths": [
                    {"path": "/var/lib/printify/data", "purpose": "printify mount"}
                ],
            },
            {},
        )
        assert bot.external_paths == [
            ExternalDecl(path="/var/lib/printify/data", purpose="printify mount")
        ]

    def test_external_paths_default_empty(self):
        bot = _coerce_bot("worker", {"expertise": ["eng"]}, {})
        assert bot.external_paths == []

    def test_external_paths_merges_defaults(self):
        bot = _coerce_bot(
            "worker",
            {
                "expertise": ["eng"],
                "external_paths": [{"path": "/opt/tool/bin", "purpose": "bot tool"}],
            },
            {
                "external_paths": [
                    {"path": "/var/lib/printify/**", "purpose": "fleet mount"}
                ]
            },
        )
        # fleet defaults first, then bot — union, deduped
        assert bot.external_paths == [
            ExternalDecl(path="/var/lib/printify/**", purpose="fleet mount"),
            ExternalDecl(path="/opt/tool/bin", purpose="bot tool"),
        ]

    def test_external_paths_relative_rejected_at_coerce(self):
        with pytest.raises(ValueError, match="absolute"):
            _coerce_bot(
                "worker",
                {
                    "expertise": ["eng"],
                    "external_paths": [{"path": "relative/x", "purpose": "p"}],
                },
                {},
            )

    def test_external_paths_missing_purpose_rejected_at_coerce(self):
        with pytest.raises(ValueError, match="purpose"):
            _coerce_bot(
                "worker",
                {
                    "expertise": ["eng"],
                    "external_paths": [{"path": "/var/lib/printify/data"}],
                },
                {},
            )


class TestLoadFleet:
    def test_load_minimal(self, fleet_dir):
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        assert fleet.name == "test-fleet"
        assert len(fleet.bots) == 2
        assert "lead" in fleet.bots
        assert "worker-1" in fleet.bots

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_fleet(tmp_path / "nonexistent.yaml")

    def test_bad_yaml_structure(self, tmp_path):
        (tmp_path / "bad.yaml").write_text("not_fleet:\n  key: val\n")
        with pytest.raises(ValueError, match="'fleet' missing"):
            load_fleet(tmp_path / "bad.yaml")


class TestAutonomousRunnerConfig:
    def test_default_none_when_omitted(self):
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.autonomous_runner is None

    def test_minimal_dataclass_construction(self):
        cfg = AutonomousRunnerConfig(
            skill="/claudna:tech-debt", cadence="1h", target_repo="org/repo"
        )
        assert cfg.skill == "/claudna:tech-debt"
        assert cfg.args == ""
        assert cfg.picker is None
        assert cfg.bypass is None
        assert cfg.pre_hooks == []
        assert cfg.post_hooks == []
        assert cfg.on_outcome == {}

    def test_full_dataclass_construction(self):
        cfg = AutonomousRunnerConfig(
            skill="/claudna:implement-plan",
            cadence="2h",
            target_repo="example-org/dbt",
            args="--source github",
            picker=AutonomousRunnerPicker(
                type="github_issues",
                label="claudna-eligible",
                state="open",
                score_by="mission_alignment",
            ),
            bypass=AutonomousRunnerBypass(
                risk_classifier="structural_vs_mechanical",
                block_on=["structural"],
                on_bypass="comment_and_label",
            ),
            pre_hooks=["/claudna:adversarial-review"],
            post_hooks=["/claudna:simplify"],
            on_outcome={"blocked": "report_and_pause"},
        )
        assert cfg.picker.score_by == "mission_alignment"
        assert cfg.bypass.block_on == ["structural"]
        assert cfg.on_outcome["blocked"] == "report_and_pause"

    def test_coerce_minimal_block(self):
        raw = {
            "expertise": ["eng"],
            "autonomous_runner": {
                "skill": "/claudna:tech-debt",
                "cadence": "1h",
                "target_repo": "org/repo",
            },
        }
        bot = _coerce_bot("test", raw, {})
        assert bot.autonomous_runner is not None
        assert bot.autonomous_runner.skill == "/claudna:tech-debt"
        assert bot.autonomous_runner.cadence == "1h"
        assert bot.autonomous_runner.target_repo == "org/repo"
        assert bot.autonomous_runner.args == ""
        assert bot.autonomous_runner.picker is None

    def test_coerce_full_block(self):
        raw = {
            "expertise": ["eng"],
            "autonomous_runner": {
                "skill": "/claudna:implement-plan",
                "cadence": "2h",
                "target_repo": "example-org/dbt",
                "args": "--source github",
                "picker": {
                    "type": "github_issues",
                    "label": "claudna-eligible",
                    "state": "open",
                    "score_by": "mission_alignment",
                },
                "bypass": {
                    "risk_classifier": "structural_vs_mechanical",
                    "block_on": ["structural"],
                    "on_bypass": "comment_and_label",
                },
                "pre_hooks": ["/claudna:adversarial-review"],
                "post_hooks": ["/claudna:simplify"],
                "on_outcome": {
                    "completed": "report",
                    "blocked": "report_and_pause",
                },
            },
        }
        bot = _coerce_bot("dbt-bot", raw, {})
        ar = bot.autonomous_runner
        assert ar.args == "--source github"
        assert ar.picker.label == "claudna-eligible"
        assert ar.bypass.block_on == ["structural"]
        assert "/claudna:adversarial-review" in ar.pre_hooks
        assert ar.on_outcome["blocked"] == "report_and_pause"

    @pytest.mark.parametrize("missing", ["skill", "cadence", "target_repo"])
    def test_missing_required_field_raises(self, missing):
        block = {
            "skill": "/claudna:tech-debt",
            "cadence": "1h",
            "target_repo": "org/repo",
        }
        del block[missing]
        raw = {"expertise": ["eng"], "autonomous_runner": block}
        with pytest.raises(ValueError, match=f"missing required field '{missing}'"):
            _coerce_bot("test", raw, {})

    def test_non_dict_block_raises(self):
        raw = {"expertise": ["eng"], "autonomous_runner": "not-a-dict"}
        with pytest.raises(ValueError, match="must be a mapping"):
            _coerce_bot("test", raw, {})

    def test_picker_defaults_applied(self):
        raw = {
            "expertise": ["eng"],
            "autonomous_runner": {
                "skill": "/claudna:tech-debt",
                "cadence": "1h",
                "target_repo": "org/repo",
                "picker": {"label": "ok-to-auto"},
            },
        }
        bot = _coerce_bot("test", raw, {})
        assert bot.autonomous_runner.picker.type == "github_issues"
        assert bot.autonomous_runner.picker.state == "open"
        assert bot.autonomous_runner.picker.score_by == "recency"
        assert bot.autonomous_runner.picker.label == "ok-to-auto"


class TestObservabilityConfig:
    # System defaults provide observability values when nothing is configured.
    # _coerce_bot sees the merged defaults dict (system + fleet).

    _SYSTEM_OBS = {
        "observability": {
            "pulse_interval": 300,
            "activity_stuck_threshold": 1800,
            "dispatch_deadline": 1800,
        }
    }

    def test_defaults_from_system(self):
        """With system defaults merged into defaults, bot gets the values."""
        bot = _coerce_bot("test", {"expertise": ["eng"]}, self._SYSTEM_OBS)
        assert bot.observability.pulse_interval == 300
        assert bot.observability.activity_stuck_threshold == 1800

    def test_none_when_no_system_defaults(self):
        """Without system defaults, observability fields are None."""
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.observability.pulse_interval is None
        assert bot.observability.activity_stuck_threshold is None

    def test_from_bot(self):
        raw = {
            "expertise": ["eng"],
            "observability": {"pulse_interval": 60, "activity_stuck_threshold": 900},
        }
        bot = _coerce_bot("test", raw, {})
        assert bot.observability.pulse_interval == 60
        assert bot.observability.activity_stuck_threshold == 900

    def test_from_defaults(self):
        defaults = {"observability": {"pulse_interval": 120, "activity_stuck_threshold": 30}}
        bot = _coerce_bot("test", {"expertise": ["eng"]}, defaults)
        assert bot.observability.pulse_interval == 120
        assert bot.observability.activity_stuck_threshold == 30

    def test_bot_overrides_defaults(self):
        defaults = {"observability": {"pulse_interval": 120, "activity_stuck_threshold": 30}}
        raw = {"expertise": ["eng"], "observability": {"pulse_interval": 60}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.observability.pulse_interval == 60
        assert bot.observability.activity_stuck_threshold == 30  # inherited from defaults

    def test_partial_bot_inherits_defaults(self):
        defaults = {"observability": {"pulse_interval": 120, "activity_stuck_threshold": 30}}
        raw = {"expertise": ["eng"], "observability": {"activity_stuck_threshold": 3}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.observability.pulse_interval == 120  # inherited from defaults
        assert bot.observability.activity_stuck_threshold == 3

    def test_a_retired_key_loads_and_is_recorded_not_read(self):
        """`observability.reap_days` has no reader since the F18 closure (#1467).
        A manifest that still sets it must load (never a crash on an old
        fleet.yaml), the key is RECORDED on the config so `validate` can say
        so, and the merge carries the record from either side."""
        bot = _coerce_bot("test", {"expertise": ["eng"], "observability": {"reap_days": 3, "pulse_interval": 60}}, {})
        assert bot.observability.pulse_interval == 60
        assert bot.observability.retired == ("reap_days",)
        assert not hasattr(bot.observability, "reap_days")
        inherited = _coerce_bot("test", {"expertise": ["eng"]}, {"observability": {"reap_days": 7}})
        assert inherited.observability.retired == ("reap_days",)
        clean = _coerce_bot("test", {"expertise": ["eng"]}, {"observability": {"pulse_interval": 60}})
        assert clean.observability.retired == ()

    def test_bot_explicit_default_value_not_dropped(self):
        """Bot explicitly sets pulse_interval to 300 (the system default) —
        must not be silently overridden by fleet default of 120."""
        defaults = {"observability": {"pulse_interval": 120}}
        raw = {"expertise": ["eng"], "observability": {"pulse_interval": 300}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.observability.pulse_interval == 300  # bot wins, not fleet's 120

    def test_bridge_heal_from_defaults(self):
        """defaults.observability.bridge_heal merges fleet-wide — the #591 fix that
        routes the keepalive-heal enable through the one path keepalive reads
        (bot.conf), unlike defaults.env which is dropped."""
        defaults = {
            "observability": {"bridge_heal": True, "bridge_heal_max_attempts": 3}
        }
        bot = _coerce_bot("test", {"expertise": ["eng"]}, defaults)
        assert bot.observability.bridge_heal is True
        assert bot.observability.bridge_heal_max_attempts == 3

    def test_bridge_heal_none_when_unset(self):
        bot = _coerce_bot("test", {"expertise": ["eng"]}, {})
        assert bot.observability.bridge_heal is None
        assert bot.observability.bridge_heal_max_attempts is None

    def test_bridge_heal_bot_can_override_default_true_to_false(self):
        """None-sentinel bool: a per-bot false must opt out of a fleet default-true
        (a naive bool() coerce would read absent as False and never inherit)."""
        defaults = {"observability": {"bridge_heal": True}}
        raw = {"expertise": ["eng"], "observability": {"bridge_heal": False}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.observability.bridge_heal is False

    def test_bridge_heal_partial_inherits_default(self):
        defaults = {
            "observability": {"bridge_heal": True, "bridge_heal_max_attempts": 3}
        }
        raw = {"expertise": ["eng"], "observability": {"bridge_heal_max_attempts": 2}}
        bot = _coerce_bot("test", raw, defaults)
        assert bot.observability.bridge_heal is True  # inherited from defaults
        assert bot.observability.bridge_heal_max_attempts == 2  # bot overrides

    def test_system_merge_threads_fleet_only_observability_to_per_bot(self, tmp_path):
        """A fleet-only observability key (bridge_heal, absent from the system-
        defaults tier) must survive the system→fleet merge AND thread all the way
        to a per-bot config through load_fleet's real defaults→_coerce_bot chain.
        #593's unit tests exercised the merge helper (and _coerce_bot) in
        isolation, so they could not catch a break in how load_fleet wires them —
        the shape that would surface "the deployed bot.conf lacks the flag" if the
        bug were in the merge/thread path (rather than, as #591's was, operational).

        The package system.yaml supplies observability.activity_stuck_threshold
        but NOT bridge_heal, so the two assertions pin both halves of the wiring
        the isolated test missed: bridge_heal reaches the bot ONLY via the fleet-
        defaults side of the merge, and activity_stuck_threshold reaches it ONLY
        by threading the system tier through merged_defaults into _coerce_bot.
        """
        root = tmp_path / "claudlobby"
        (root / "library" / "expertise").mkdir(parents=True)
        (root / "library" / "expertise" / "eng.md").write_text("# Eng\n\nBuild.\n")
        (root / "fleet.yaml").write_text(
            dedent("""\
                fleet:
                  name: test-fleet
                  manager: lead
                  service_prefix: com.test
                  defaults:
                    observability:
                      bridge_heal: true
                  bots:
                    lead:
                      expertise: [eng]
            """)
        )

        fleet, _md = load_fleet(root / "fleet.yaml")
        obs = fleet.bots["lead"].observability
        # Fleet-only key survives the merge and reaches the per-bot config.
        assert obs.bridge_heal is True
        # System-only key threads through merged_defaults into _coerce_bot.
        assert obs.activity_stuck_threshold == 1800


class TestGitCredentialsParsing:
    """`git_credentials` maps org -> env var NAME. Names are contracts and belong
    in git; only values live in the gitignored .env. Every rejection path is
    tested here because each one exists to stop config that would otherwise
    compose successfully and then silently not work.

    Spec: documentation/plans/archive/2026-07-27-per-org-git-credential-routing.md
    """

    def _load(self, root, body: str):
        root.mkdir(parents=True, exist_ok=True)
        (root / "fleet.yaml").write_text(
            dedent(f"""\
                fleet:
                  name: test-fleet
                  manager: lead
                  service_prefix: com.test
                  bots:
                    lead:
                      expertise: [eng]
                {body}
            """)
        )
        return load_fleet(root / "fleet.yaml")

    def test_bot_tier_merges_over_fleet_defaults_per_org(self, tmp_path):
        """Merge, not replace — a bot adds an org without restating the fleet's."""
        root = tmp_path / "f"
        root.mkdir(parents=True)
        (root / "fleet.yaml").write_text(
            dedent("""\
                fleet:
                  name: test-fleet
                  manager: lead
                  service_prefix: com.test
                  defaults:
                    git_credentials:
                      OrgA: ORG_A_PAT
                  bots:
                    lead:
                      expertise: [eng]
                      git_credentials:
                        OrgB: ORG_B_PAT
            """)
        )
        fleet, _md = load_fleet(root / "fleet.yaml")
        assert fleet.bots["lead"].git_credentials == {
            "OrgA": "ORG_A_PAT",
            "OrgB": "ORG_B_PAT",
        }

    def test_bot_tier_wins_for_the_same_org(self, tmp_path):
        root = tmp_path / "f"
        root.mkdir(parents=True)
        (root / "fleet.yaml").write_text(
            dedent("""\
                fleet:
                  name: test-fleet
                  manager: lead
                  service_prefix: com.test
                  defaults:
                    git_credentials:
                      OrgA: FLEET_PAT
                  bots:
                    lead:
                      expertise: [eng]
                      git_credentials:
                        OrgA: BOT_PAT
            """)
        )
        fleet, _md = load_fleet(root / "fleet.yaml")
        assert fleet.bots["lead"].git_credentials == {"OrgA": "BOT_PAT"}

    def test_absent_is_empty_not_an_error(self, tmp_path):
        fleet, _md = self._load(tmp_path / "f", "")
        assert fleet.bots["lead"].git_credentials == {}

    def test_repo_scoped_key_is_rejected(self, tmp_path):
        """A repo-scoped key would silently never match, so fail loudly."""
        with pytest.raises(ValueError, match="must be an org name"):
            self._load(
                tmp_path / "f",
                "      git_credentials:\n                        OrgA/repo: SOME_PAT",
            )

    def test_a_pasted_token_is_rejected(self, tmp_path):
        """A real token IS a valid shell identifier, so the name check alone
        cannot catch it — and it would be interpolated verbatim into a composed,
        world-readable gitconfig. The prefix guard is the only thing standing
        between a plausible typo and a leaked secret."""
        with pytest.raises(ValueError, match="looks like a TOKEN VALUE"):
            self._load(
                tmp_path / "f",
                "      git_credentials:\n"
                "                        OrgA: ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
            )

    def test_a_malformed_env_var_name_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="must be an env var NAME"):
            self._load(
                tmp_path / "f",
                "      git_credentials:\n                        OrgA: 'not a name!'",
            )

    def test_non_mapping_is_rejected_with_the_expected_shape(self, tmp_path):
        with pytest.raises(ValueError, match="git_credentials"):
            self._load(
                tmp_path / "f", "      git_credentials: [OrgA, ORG_A_PAT]"
            )

    def test_fleet_tier_error_names_the_fleet_not_the_bot(self, tmp_path):
        """Provenance matters: a mistake in fleet defaults must not be reported
        against a bot that merely inherited it."""
        root = tmp_path / "f"
        root.mkdir(parents=True)
        (root / "fleet.yaml").write_text(
            dedent("""\
                fleet:
                  name: test-fleet
                  manager: lead
                  service_prefix: com.test
                  defaults:
                    git_credentials:
                      OrgA/repo: SOME_PAT
                  bots:
                    lead:
                      expertise: [eng]
            """)
        )
        with pytest.raises(ValueError, match="fleet defaults"):
            load_fleet(root / "fleet.yaml")


class TestTelegramTokenEnvParsing:
    """`telegram.token_env` is the NAME of the env var holding a bot's Telegram
    token (#2972). It is checked at load the way `git_credentials` names are:
    since #2970 the daily credential check reads it through the shared
    declaration walk, which refuses the whole fleet on a name that is not a
    shell variable name, so a malformed one is refused here instead, naming the
    tier that wrote it. An empty one loads as absent, as every reader of it
    already reads it."""

    @staticmethod
    def _fleet(root, *, bot_token_env=None, defaults_token_env=None):
        lines = ["fleet:", "  name: test-fleet", "  manager: lead", "  service_prefix: com.test"]
        if defaults_token_env is not None:
            lines += ["  defaults:", "    telegram:", f"      token_env: '{defaults_token_env}'"]
        lines += ["  bots:", "    lead:", "      expertise: [eng]"]
        if bot_token_env is not None:
            lines += ["      telegram:", f"        token_env: '{bot_token_env}'"]
        root.mkdir(parents=True, exist_ok=True)
        (root / "fleet.yaml").write_text("\n".join(lines) + "\n")
        return root / "fleet.yaml"

    @pytest.mark.parametrize("value", ["MY-TOKEN", "MY TOKEN"])
    def test_a_malformed_name_is_refused_at_load_naming_the_bot_and_the_field(
        self, tmp_path, value
    ):
        with pytest.raises(ValueError) as refused:
            load_fleet(self._fleet(tmp_path / "f", bot_token_env=value))
        message = str(refused.value)
        assert "bot 'lead'" in message
        assert "telegram.token_env" in message
        # The value is not repeated: a token written in place of a name has a
        # colon, so it is refused here, and the message would print it.
        assert value not in message

    def test_a_valid_name_loads_unchanged(self, tmp_path):
        fleet, _md = load_fleet(self._fleet(tmp_path / "f", bot_token_env="TELEGRAM_TOKEN_LEAD"))
        assert fleet.bots["lead"].telegram.token_env == "TELEGRAM_TOKEN_LEAD"

    def test_the_plugins_own_variable_still_loads(self, tmp_path):
        """`TELEGRAM_BOT_TOKEN`, the self-referential name (#750), is a name too."""
        fleet, _md = load_fleet(self._fleet(tmp_path / "f", bot_token_env="TELEGRAM_BOT_TOKEN"))
        telegram = fleet.bots["lead"].telegram
        assert telegram.token_env == "TELEGRAM_BOT_TOKEN"
        assert telegram.token_env_is_self_referential

    def test_a_token_written_in_place_of_a_name_is_refused_without_printing_it(self, tmp_path):
        token = "8888888:AAAAAAAAAAAAAAAAAAAA"  # the fake placeholder, shaped like a bot token
        with pytest.raises(ValueError, match="telegram.token_env") as refused:
            load_fleet(self._fleet(tmp_path / "f", bot_token_env=token))
        assert token not in str(refused.value)

    def test_an_empty_name_loads_as_absent(self, tmp_path):
        """No refusal: the composer, the declarations walk, the validator and
        start-bot.sh all read an empty token_env as not set."""
        fleet, _md = load_fleet(self._fleet(tmp_path / "f", bot_token_env=""))
        assert fleet.bots["lead"].telegram.token_env is None

    def test_a_malformed_name_in_fleet_defaults_names_the_fleet_not_the_bot(self, tmp_path):
        """A mistake in fleet defaults is not reported against a bot that only
        inherited it (the `git_credentials` precedent)."""
        with pytest.raises(ValueError, match="^fleet defaults: telegram.token_env"):
            load_fleet(self._fleet(tmp_path / "f", defaults_token_env="MY-TOKEN"))


@pytest.mark.parametrize(
    "defaults,raw,expected",
    [
        ({}, {}, (None, None)),
        ({"harvest": True}, {"harvest": False}, (None, False)),
        ({"session_summary": True}, {"harvest": True}, (True, True)),
        ({"session_summary": True}, {"session_summary": None}, (True, None)),
    ],
)
def test_claudna_fieldwise_merge(defaults, raw, expected):
    cfg = _coerce_bot(
        "b", {"expertise": ["x"], "claudna": raw}, {"claudna": defaults}
    ).claudna
    assert (cfg.session_summary, cfg.harvest) == expected


@pytest.mark.parametrize(
    "raw",
    [
        {"harvest": "true"},
        {"nonesuch": True},
        {"harvest": True, "session_summary": False},
    ],
)
def test_claudna_strict_fields_and_merged_cross_field_rule(raw):
    with pytest.raises(ValueError, match="claudna"):
        _coerce_bot("b", {"expertise": ["x"], "claudna": raw}, {})
    with pytest.raises(ValueError, match="harvest.*session_summary"):
        _coerce_bot(
            "b",
            {"expertise": ["x"], "claudna": {"session_summary": False}},
            {"claudna": {"harvest": True}},
        )


def test_registered_mappings_refuse_unknown_keys():
    from claudlobby.config import _parse_strict_mapping, _STRICT_MAPPING_FIELDS

    for head, fields in _STRICT_MAPPING_FIELDS.items():
        with pytest.raises(ValueError, match="nonesuch.*accepted"):
            _parse_strict_mapping({"nonesuch": True}, head, fields)


@pytest.mark.parametrize("tier", ["bot", "fleet.defaults", "built_in"])
def test_claudna_scalar_origin_from_authored_tiers(tmp_path, tier):
    from claudlobby.config import scalar_config_origin

    raw = {"name": "canary", "manager": "b", "bots": {"b": {"expertise": ["x"]}}}
    if tier == "bot":
        raw["bots"]["b"]["claudna"] = {"harvest": True}
    if tier == "fleet.defaults":
        raw["defaults"] = {"claudna": {"harvest": True}}
    path = tmp_path / "fleet.yaml"
    path.write_text(yaml.safe_dump({"fleet": raw}))
    _, defaults = load_fleet(path)
    assert scalar_config_origin(path, defaults, "claudna.harvest", bot="b") == (
        tier,
        None
        if tier == "built_in"
        else f"fleet.{('bots.b' if tier == 'bot' else 'defaults')}.claudna.harvest",
    )
    with pytest.raises(NotImplementedError):
        scalar_config_origin(path, defaults, "claudna", bot="b")
