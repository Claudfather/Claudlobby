"""Tests for the system defaults tier.

Covers:
- Three-layer merge (system < fleet-defaults < bot-stanza)
- Hook dedup by (command, matcher)
- Opt-out via system_defaults: false and per-category
- Timer generation
- Backwards compat: existing fleet.yaml with manual hooks/observability
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from pathlib import Path
from textwrap import dedent

import pytest

from claudlobby.config import (
    BotConfig,
    FleetConfig,
    SystemDefaultsConfig,
    _hook_key,
    _load_system_defaults,
    _merge_hooks_dedup,
    _merge_system_into_defaults,
    load_fleet,
)
from tests.package_fixtures import git_package, source_package
from claudlobby.paths import Paths
from tests.conftest import install_real_template


def _write_fleet(root: Path, fleet_yaml: str) -> Path:
    (root / "library" / "expertise").mkdir(parents=True, exist_ok=True)
    (root / "library" / "expertise" / "eng.md").write_text("# Eng\n\nBuild.\n")
    (root / "lib").mkdir(exist_ok=True)
    fleet_path = root / "fleet.yaml"
    fleet_path.write_text(dedent(fleet_yaml))
    return fleet_path


# ---------------------------------------------------------------------------
# _hook_key
# ---------------------------------------------------------------------------


class TestHookKey:
    def test_command_only(self):
        assert _hook_key({"command": "foo.sh"}) == ("foo.sh", "")

    def test_command_and_matcher(self):
        assert _hook_key({"command": "foo.sh", "matcher": "Bash"}) == ("foo.sh", "Bash")

    def test_empty_dict(self):
        assert _hook_key({}) == ("", "")


# ---------------------------------------------------------------------------
# _merge_hooks_dedup
# ---------------------------------------------------------------------------


class TestMergeHooksDedup:
    def test_base_first_ordering(self):
        base = {"PreToolUse": [{"command": "a.sh"}, {"command": "b.sh"}]}
        override = {"PreToolUse": [{"command": "c.sh"}]}
        result = _merge_hooks_dedup(base, override)
        cmds = [e["command"] for e in result["PreToolUse"]]
        assert cmds == ["a.sh", "b.sh", "c.sh"]

    def test_override_wins_on_collision(self):
        base = {"PreToolUse": [{"command": "vitals.sh"}]}
        override = {"PreToolUse": [{"command": "vitals.sh", "timeout": 10}]}
        result = _merge_hooks_dedup(base, override)
        assert len(result["PreToolUse"]) == 1
        assert result["PreToolUse"][0]["timeout"] == 10

    def test_different_matchers_kept(self):
        base = {"PreToolUse": [{"command": "log.sh"}]}
        override = {"PreToolUse": [{"command": "log.sh", "matcher": "Bash"}]}
        result = _merge_hooks_dedup(base, override)
        assert len(result["PreToolUse"]) == 2

    def test_empty_base(self):
        result = _merge_hooks_dedup({}, {"PreToolUse": [{"command": "a.sh"}]})
        assert len(result["PreToolUse"]) == 1

    def test_empty_override(self):
        result = _merge_hooks_dedup({"PreToolUse": [{"command": "a.sh"}]}, {})
        assert len(result["PreToolUse"]) == 1

    def test_events_merged(self):
        base = {"PreToolUse": [{"command": "a.sh"}]}
        override = {"PostToolUse": [{"command": "b.sh"}]}
        result = _merge_hooks_dedup(base, override)
        assert "PreToolUse" in result
        assert "PostToolUse" in result


# ---------------------------------------------------------------------------
# _merge_system_into_defaults
# ---------------------------------------------------------------------------


class TestMergeSystemIntoDefaults:
    def test_system_provides_hooks(self):
        system = {"hooks": {"PreToolUse": [{"command": "sys.sh"}]}}
        result = _merge_system_into_defaults(system, {})
        assert result["hooks"]["PreToolUse"][0]["command"] == "sys.sh"

    def test_fleet_overrides_observability(self):
        system = {"observability": {"pulse_interval": 300, "activity_stuck_threshold": 1800}}
        defaults = {"observability": {"pulse_interval": 600}}
        result = _merge_system_into_defaults(system, defaults)
        assert result["observability"]["pulse_interval"] == 600
        assert result["observability"]["activity_stuck_threshold"] == 1800

    def test_fleet_non_hook_keys_win(self):
        system = {"model": "sonnet"}
        defaults = {"model": "opus"}
        result = _merge_system_into_defaults(system, defaults)
        assert result["model"] == "opus"

    def test_system_fills_missing_keys(self):
        system = {"observability": {"pulse_interval": 300}}
        result = _merge_system_into_defaults(system, {})
        assert result["observability"]["pulse_interval"] == 300

    def test_hooks_deduped_during_merge(self):
        system = {"hooks": {"PreToolUse": [{"command": "vitals.sh"}]}}
        defaults = {"hooks": {"PreToolUse": [{"command": "vitals.sh", "timeout": 5}]}}
        result = _merge_system_into_defaults(system, defaults)
        # Fleet version wins (override), but only one entry
        assert len(result["hooks"]["PreToolUse"]) == 1
        assert result["hooks"]["PreToolUse"][0].get("timeout") == 5


# ---------------------------------------------------------------------------
# SystemDefaultsConfig parsing
# ---------------------------------------------------------------------------


class TestSystemDefaultsConfig:
    def test_default_all_enabled(self):
        cfg = SystemDefaultsConfig()
        assert cfg.enabled is True
        assert cfg.hooks is True
        assert cfg.timers is True
        assert cfg.observability is True
        assert cfg.guardrails is True

    def test_false_disables_all(self):
        from claudlobby.config import _coerce_system_defaults

        cfg = _coerce_system_defaults(False)
        assert cfg.enabled is False

    def test_per_category_disable(self):
        from claudlobby.config import _coerce_system_defaults

        cfg = _coerce_system_defaults({"hooks": False, "timers": False})
        assert cfg.enabled is True
        assert cfg.hooks is False
        assert cfg.timers is False
        assert cfg.observability is True
        assert cfg.guardrails is True

    def test_per_category_disable_guardrails(self):
        from claudlobby.config import _coerce_system_defaults

        cfg = _coerce_system_defaults({"guardrails": False})
        assert cfg.enabled is True
        assert cfg.guardrails is False
        assert cfg.hooks is True

    def test_none_returns_default(self):
        from claudlobby.config import _coerce_system_defaults

        cfg = _coerce_system_defaults(None)
        assert cfg.enabled is True


# ---------------------------------------------------------------------------
# load_fleet integration
# ---------------------------------------------------------------------------


class TestLoadFleetSystemDefaults:
    def test_stock_claude_hooks_do_not_reach_codex_peers(self, tmp_path):
        path = _write_fleet(tmp_path, """\
            fleet:
              name: mixed
              manager: lead
              system_defaults: {hooks: false}
              defaults: {agent_cli: codex}
              bots:
                lead: {expertise: [eng], manages: [worker, analyst]}
                worker: {expertise: [eng], reports_to: lead}
                analyst:
                  expertise: [eng]
                  agent_cli: claude
                  reports_to: lead
                  system_defaults: {hooks: true}
            """)
        fleet, defaults = load_fleet(path)
        assert not defaults.get("hooks")
        assert not fleet.bots["lead"].hooks and not fleet.bots["worker"].hooks
        hooks = fleet.bots["analyst"].hooks
        assert hooks == _load_system_defaults()["defaults"]["hooks"]
        assert [h["command"] for h in hooks["UserPromptSubmit"]].count(
            "$CLAUDLOBBY_NATIVE_DIR/plane-dispatch-in.sh") == 1

    def test_runtime_selects_only_its_own_unset_channels_and_remote_control(self, tmp_path):
        from claudlobby.config import scalar_config_origin

        path = _write_fleet(tmp_path, """\
            fleet:
              name: mixed
              manager: lead
              defaults: {agent_cli: codex}
              bots:
                lead: {expertise: [eng]}
                worker: {expertise: [eng], agent_cli: claude}
            """)
        fleet, defaults = load_fleet(path)
        lead, worker = fleet.bots["lead"], fleet.bots["worker"]
        assert lead.channels == [] and lead.remote_control is False
        assert scalar_config_origin(path, defaults, "remote_control", bot="lead") == ("built_in", None)
        assert worker.channels == ["plugin:telegram@claude-plugins-official"]
        assert worker.remote_control is False

        # An explicitly inherited channel must reach validation even on
        # a provider that cannot run it. Never silently drop policy.
        path.write_text(path.read_text().replace(
            "{agent_cli: codex}", "{agent_cli: codex, channels: [explicit], remote_control: true}"))
        fleet, defaults = load_fleet(path)
        lead = fleet.bots["lead"]
        assert lead.channels == ["explicit"] and lead.remote_control is True
        assert scalar_config_origin(path, defaults, "remote_control", bot="lead")[0] == "fleet.defaults"

    @pytest.mark.parametrize("provider,fleet_setting,bot_setting", [
        ("codex", "{hooks: false}", "true"),
        ("claude", "false", "true"),
        ("claude", "true", "false"),
        ("claude", "{hooks: false}", "'true'"),
    ])
    def test_stock_hooks_cannot_cross_providers_or_disable_guards(
            self, tmp_path, provider, fleet_setting, bot_setting):
        path = _write_fleet(tmp_path, f"""\
            fleet:
              name: mixed
              system_defaults: {fleet_setting}
              bots:
                worker:
                  expertise: [eng]
                  agent_cli: {provider}
                  system_defaults: {{hooks: {bot_setting}}}
            """)
        with pytest.raises(ValueError, match="worker.*system_defaults.*hooks"):
            load_fleet(path)

    def test_system_defaults_inject_hooks(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        bot = fleet.bots["worker"]
        # System hooks should be present
        assert "PreToolUse" in bot.hooks
        cmds = [h["command"] for h in bot.hooks["PreToolUse"]]
        assert "$CLAUDLOBBY_NATIVE_DIR/bot-vitals.sh" in cmds

    def test_system_defaults_inject_observability(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        bot = fleet.bots["worker"]
        assert bot.observability.pulse_interval == 300
        assert bot.observability.activity_stuck_threshold == 1800
        # the tier's default is a DAY since chunk M-A (#1481: a deadline by default
        # so the watchdog and the re-check have a clock); 1800 was the pre-M value
        assert bot.observability.dispatch_deadline == 86400

    def test_fleet_hooks_dedup_with_system(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              defaults:
                hooks:
                  PreToolUse:
                    - command: "$CLAUDLOBBY_NATIVE_DIR/bot-vitals.sh"
                      timeout: 10
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        bot = fleet.bots["worker"]
        pre = bot.hooks["PreToolUse"]
        vitals = [h for h in pre if "bot-vitals.sh" in h.get("command", "")]
        # Deduped: fleet version wins with timeout=10
        assert len(vitals) == 1
        assert vitals[0].get("timeout") == 10

    def test_system_defaults_false_no_injection(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              system_defaults: false
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        bot = fleet.bots["worker"]
        assert bot.hooks == {}
        assert bot.observability.pulse_interval is None

    def test_per_category_disable_hooks(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              system_defaults:
                hooks: false
                observability: true
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        bot = fleet.bots["worker"]
        # No system hooks injected
        assert bot.hooks == {}
        # But observability is still populated
        assert bot.observability.pulse_interval == 300

    def test_merged_defaults_returned(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              defaults:
                observability:
                  pulse_interval: 600
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        # Fleet override wins
        assert merged["observability"]["pulse_interval"] == 600
        # System default fills in missing
        assert merged["observability"]["activity_stuck_threshold"] == 1800

    def test_fleet_config_has_system_defaults(self, tmp_path):
        root = tmp_path / "claudlobby"
        fleet_path = _write_fleet(
            root,
            """\
            fleet:
              name: test-fleet
              manager: worker
              service_prefix: com.test
              system_defaults:
                timers: false
              bots:
                worker:
                  expertise: [eng]
            """,
        )
        fleet, merged = load_fleet(fleet_path)
        assert fleet.system_defaults.timers is False
        assert fleet.system_defaults.hooks is True


# ---------------------------------------------------------------------------
# system_defaults.yaml file
# ---------------------------------------------------------------------------


class TestDefaultGuardrails:
    """DEFAULT_GUARDRAILS compose onto every bot unless explicitly opted out."""

    def test_lands_on_every_bot_with_no_config(self, tmp_path):
        fleet, _ = load_fleet(
            _write_fleet(
                tmp_path / "claudlobby",
                """\
                fleet:
                  name: test-fleet
                  manager: second
                  service_prefix: com.test
                  bots:
                    worker:
                      expertise: [eng]
                    second:
                      expertise: [eng]
                """,
            )
        )
        for name in ("worker", "second"):
            assert "claudlobby-dev-in-projects" in fleet.bots[name].guardrails

    def test_per_category_opt_out(self, tmp_path):
        fleet, _ = load_fleet(
            _write_fleet(
                tmp_path / "claudlobby",
                """\
                fleet:
                  name: test-fleet
                  manager: worker
                  service_prefix: com.test
                  system_defaults:
                    guardrails: false
                  bots:
                    worker:
                      expertise: [eng]
                """,
            )
        )
        assert "claudlobby-dev-in-projects" not in fleet.bots["worker"].guardrails

    def test_kill_switch_opts_out(self, tmp_path):
        fleet, _ = load_fleet(
            _write_fleet(
                tmp_path / "claudlobby",
                """\
                fleet:
                  name: test-fleet
                  manager: worker
                  service_prefix: com.test
                  system_defaults: false
                  bots:
                    worker:
                      expertise: [eng]
                """,
            )
        )
        assert "claudlobby-dev-in-projects" not in fleet.bots["worker"].guardrails

    def test_fleet_declaring_defaults_guardrails_does_not_drop_the_default(
        self, tmp_path
    ):
        """A fleet listing its own guardrails must not silently lose the default.

        Not hypothetical: fleet.yaml.seed ships a `defaults.guardrails` list, so
        EVERY newly seeded fleet declares one.  _merge_system_into_defaults
        replaces a fleet-set key rather than combining it, so applying the
        default through that merge would drop it for exactly the new fleets this
        change exists to protect — while every other test in the suite still
        passed.
        """
        fleet, _ = load_fleet(
            _write_fleet(
                tmp_path / "claudlobby",
                """\
                fleet:
                  name: test-fleet
                  manager: worker
                  service_prefix: com.test
                  defaults:
                    guardrails: [no-push-main, no-destructive-git, pii-protection]
                  bots:
                    worker:
                      expertise: [eng]
                """,
            )
        )
        guardrails = fleet.bots["worker"].guardrails
        assert "claudlobby-dev-in-projects" in guardrails
        # The fleet's own declarations survive alongside it.
        assert "no-push-main" in guardrails
        assert "pii-protection" in guardrails

    def test_not_duplicated_when_already_declared(self, tmp_path):
        fleet, _ = load_fleet(
            _write_fleet(
                tmp_path / "claudlobby",
                """\
                fleet:
                  name: test-fleet
                  manager: worker
                  service_prefix: com.test
                  bots:
                    worker:
                      expertise: [eng]
                      guardrails: [claudlobby-dev-in-projects]
                """,
            )
        )
        guardrails = fleet.bots["worker"].guardrails
        assert guardrails.count("claudlobby-dev-in-projects") == 1


class TestSystemDefaultsFile:
    def test_loads_from_package(self):
        raw = _load_system_defaults()
        assert "host" in raw
        d = raw["defaults"]
        assert "hooks" in d
        # the #1402 telegram-carrier hooks ship in the package defaults —
        # the composed-render probe was session-only, this pins the entries
        flat = json.dumps(d["hooks"])
        assert "plane-telegram-out.sh" in flat
        assert "plane-telegram-in.sh" in flat
        assert "mcp__plugin_telegram_telegram__reply" in flat
        assert "observability" in d
        assert "jobs" in d
        assert "fleet-pulse" in d["jobs"]
        assert "keepalive" in d["jobs"]
        assert "log-rotation" in d["jobs"]
        assert "creds-check" in d["jobs"]
        assert "weekly-worker-restart" in d["jobs"]


# ---------------------------------------------------------------------------
# Fleet timer generation
# ---------------------------------------------------------------------------


class TestComposeFleetTimers:
    def test_generates_timer_units(self, tmp_path):
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")
        merged = _default_merged()

        timers_dir = compose_fleet_timers(fleet, paths, merged)
        assert timers_dir.is_dir()

        # Check fleet-pulse timer
        svc = timers_dir / "com.test.fleet-pulse.service"
        timer = timers_dir / "com.test.fleet-pulse.timer"
        plist = timers_dir / "com.test.fleet-pulse.plist"
        assert svc.is_file()
        assert timer.is_file()
        assert plist.is_file()

        svc_text = svc.read_text()
        assert "Type=oneshot" in svc_text
        assert '"--fleet" "test-fleet" "fleet" "pulse"' in svc_text
        # The unit's own limit: the 233 s ceiling plus the stop's budget (the grace,
        # the reap and the CLI's exit), then 1 s per systemd kill phase (#2347).
        # Only the pulse has one.
        assert "TimeoutStartSec=254" in svc_text and "TimeoutStopSec=1" in svc_text
        keepalive = (timers_dir / "com.test.keepalive.service").read_text()
        assert "TimeoutStartSec" not in keepalive

        timer_text = timer.read_text()
        # Every 300 s, anchored to the clock at minute 0 of each five (#1654).
        assert "OnCalendar=*-*-* *:00/5:" in timer_text and "-- tick every 300s" in timer_text
        assert "OnUnitActiveSec" not in timer_text
        assert "OnBootSec" not in timer_text

    def test_the_pulse_units_limit_follows_a_configured_cap(self, tmp_path):
        from claudlobby.composer import compose_fleet_timers
        from claudlobby.config import FleetPulseConfig

        fleet = FleetConfig(
            manager="lead",
            bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])},
            name="test-fleet",
            service_prefix="com.test",
            fleet_pulse=FleetPulseConfig(timeout_s=600),
        )
        timers_dir = compose_fleet_timers(fleet, self._paths(tmp_path), _default_merged())
        svc_text = (timers_dir / "com.test.fleet-pulse.service").read_text()
        # The configured cap plus the stop's budget: the grace, the reap and the CLI's exit.
        assert "TimeoutStartSec=621" in svc_text

    def test_timer_units_carry_telegram_group_chat_id(self, tmp_path):
        """Fleet timers carry the fleet Telegram group, so a scheduled job's
        alert goes to the fleet chat from its minimal
        scheduler env (#542). Both the systemd .service and launchd .plist."""
        from claudlobby.composer import compose_fleet_timers

        paths = self._paths(tmp_path)
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])},
            name="test-fleet",
            service_prefix="com.test",
            telegram_group_chat_id="-1009999999999",
        )
        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        svc = (timers_dir / "com.test.creds-check.service").read_text()
        assert "Environment=TELEGRAM_GROUP_CHAT_ID=-1009999999999" in svc

        plist = (timers_dir / "com.test.creds-check.plist").read_text()
        assert "<key>TELEGRAM_GROUP_CHAT_ID</key>" in plist
        assert "<string>-1009999999999</string>" in plist

    def test_no_bot_in_the_fleet_chat_is_a_validator_warning(self):
        """No declared channel bot is in the fleet chat: the runtime will refuse
        every fleet-timer alert (#1771), so the validator says so at generate."""
        from claudlobby.validator import ValidationReport, _validate_alert_pair

        fleet = FleetConfig(manager="alpha",
            name="test-fleet",
            service_prefix="com.test",
            telegram_group_chat_id="-1009999999999",
            bots={"alpha": self._channel_bot("alpha", chat="-1008888888888")},
        )
        report = ValidationReport()
        _validate_alert_pair(fleet, report)
        assert any("no declared channel bot is in the fleet chat" in w for w in report.warnings)

    @pytest.mark.parametrize(("fleet_chat", "lead", "aide", "pulse", "warns"), [
        (None, "telegram", "none", None, "has no Telegram chat"),
        ("-1009999999999", "none", "none", None, "is not a Telegram channel bot"),
        # #3127: aide, a channel bot in the chat, sends; alert-sender names it.
        ("-1009999999999", "none", "telegram", None, None),
        ("-1009999999999", "telegram", "none", None, None),
        (None, "telegram-own-chat", "none", None, None),
        ("-1009999999999", "none", "telegram", ("-1007777777777", "/srv/escalation"), None),
        ("-1009999999999", "none", "telegram", ("-1007777777777", None), None),
        (None, "none", "none", None, None),
        (None, "default", "default", None, None),
    ], ids=["telegram-manager-without-a-chat", "no-channel-bot-in-the-chat",
            "manager-without-telegram", "fleet-chat", "own-chat", "declared-pair",
            "chat-without-its-sender", "no-telegram", "telegram-channel-by-default-only"])
    def test_a_fleet_whose_alerts_reach_only_the_managers_pane_is_a_validator_warning(
            self, fleet_chat, lead, aide, pulse, warns):
        """#2654: with neither a declared pair nor the manager's own chat, `fleet
        notify` and a failed job alert the manager's pane only. A fleet that sets up
        no Telegram is not warned, though its bots take the Telegram channel by
        default, and a chat without its sender is alert-unpaired's."""
        from claudlobby.config import FleetPulseConfig, TelegramConfig
        from claudlobby.validator import ValidationReport, _validate_alert_target

        def bot(bot_id, kind):
            # "default": the channel bot every bot is unless it says otherwise,
            # with no Telegram set up; "telegram": the documented token_env.
            if kind == "none":
                return BotConfig(bot_id=bot_id, name=bot_id, expertise=["eng"], channels=[])
            if kind == "default":
                return BotConfig(bot_id=bot_id, name=bot_id, expertise=["eng"])
            chat = "-1008888888888" if kind == "telegram-own-chat" else None
            return BotConfig(bot_id=bot_id, name=bot_id, expertise=["eng"],
                             channels=["plugin:telegram@claude-plugins-official"],
                             telegram=TelegramConfig(token_env="TELEGRAM_BOT_TOKEN", chat_id=chat))

        fleet = FleetConfig(manager="lead", name="test-fleet", service_prefix="com.test",
                            telegram_group_chat_id=fleet_chat,
                            bots={"lead": bot("lead", lead), "aide": bot("aide", aide)},
                            fleet_pulse=None if pulse is None else FleetPulseConfig(
                                escalation_chat_id=pulse[0], escalation_state_dir=pulse[1]))
        report = ValidationReport()
        _validate_alert_target(fleet, report)
        found = [message for kind, message in report.categorized() if kind == "alert-pane-only"]
        if warns is None:
            assert found == []
        else:
            assert len(found) == 1 and warns in found[0], found
            assert found[0].startswith("fleet manager 'lead' ")

    @pytest.mark.parametrize(("lead_chat", "lead_channel", "pulse", "sent_as", "paths", "why"), [
        (None, False, False, "aide", ("fleet-timer", "`fleet notify`"),
         "lead is not a Telegram channel bot"),
        ("-1008888888888", True, False, "aide", ("fleet-timer",),
         "lead is not in this alert chat"),
        (None, True, False, None, (), ""),
        # The pair is composed into the fleet-pulse unit alone: the other timers
        # still alert the fleet chat as aide.
        (None, False, True, "aide", ("fleet-timer alerts to the fleet chat other than fleet-pulse's",),
         "lead is not a Telegram channel bot"),
    ], ids=["manager-without-telegram", "manager-in-another-chat", "manager-in-the-chat",
            "declared-pair"])
    def test_a_fleet_alert_sent_as_a_bot_other_than_the_manager_is_a_validator_warning(
            self, lead_chat, lead_channel, pulse, sent_as, paths, why):
        """#3127: config validate, and doctor's fleet-yaml rung with it, names the
        bot the runtime sends a fleet alert as when it is not the fleet manager.
        `aide` is a channel bot in the fleet chat and sorts first. A declared
        fleet_pulse pair moves only fleet-pulse's alerts and `fleet notify`'s."""
        from claudlobby.config import FleetPulseConfig
        from claudlobby.validator import ValidationReport, _validate_alert_sender

        lead = (self._channel_bot("lead", chat=lead_chat) if lead_channel else
                BotConfig(bot_id="lead", name="lead", expertise=["eng"], channels=[]))
        fleet = FleetConfig(manager="lead", name="test-fleet", service_prefix="com.test",
                            telegram_group_chat_id="-1009999999999",
                            bots={"lead": lead, "aide": self._channel_bot("aide")},
                            fleet_pulse=FleetPulseConfig(
                                escalation_chat_id="-1007777777777",
                                escalation_state_dir="/srv/escalation") if pulse else None)
        report = ValidationReport()
        _validate_alert_sender(fleet, report)
        found = [message for kind, message in report.categorized() if kind == "alert-sender"]
        if sent_as is None:
            assert found == []
            return
        assert len(found) == 1, found
        assert f"are sent as '{sent_as}', not the fleet manager 'lead': {why}" in found[0], found
        for path in paths:
            assert path in found[0], found
        assert ("other than fleet-pulse's" in found[0]) == pulse, found
        if "`fleet notify`" not in paths:
            # The manager sends `fleet notify` in its own chat itself, or the pair does.
            assert "`fleet notify`" not in found[0], found

    @staticmethod
    def _paths(tmp_path):
        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        return Paths(root=root, fleet_dir=root, package=git_package(root))

    @staticmethod
    def _channel_bot(bot_id, chat=None):
        from claudlobby.config import BotConfig, TelegramConfig

        return BotConfig(
            bot_id=bot_id, name=bot_id, expertise=["eng"],
            telegram=TelegramConfig(handle=f"{bot_id}_bot", chat_id=chat),
        )

    def test_timer_units_omit_chat_id_when_absent(self, tmp_path):
        """No fleet chat id -> no TELEGRAM_GROUP_CHAT_ID env (chat-less fleets,
        host jobs). The var is only emitted when the fleet declares one."""
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")
        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        svc = (timers_dir / "com.test.creds-check.service").read_text()
        assert "TELEGRAM_GROUP_CHAT_ID" not in svc

    def test_interval_from_resolves(self, tmp_path):
        from claudlobby.composer import _resolve_timer_schedule

        sched = _resolve_timer_schedule(
            {"interval_from": "observability.pulse_interval"},
            {"observability": {"pulse_interval": 600}},
        )
        assert sched == {"type": "interval", "seconds": 600, "startup": 600, "phase": 0, "calendar": None}

    def test_calendar_schedule(self, tmp_path):
        from claudlobby.composer import _resolve_timer_schedule

        sched = _resolve_timer_schedule(
            {"schedule": "*-*-* 06:00:00"},
            {},
        )
        assert sched == {"type": "calendar", "expression": "*-*-* 06:00:00"}

    def test_static_interval(self, tmp_path):
        from claudlobby.composer import _resolve_timer_schedule

        sched = _resolve_timer_schedule({"interval": 60}, {})
        assert sched == {"type": "interval", "seconds": 60, "startup": 60, "phase": 0, "calendar": None}

    def test_calendar_timer_uses_oncalendar(self, tmp_path):
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")

        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        timer = timers_dir / "com.test.reload-fleet.timer"
        assert timer.is_file()
        timer_text = timer.read_text()
        assert "OnCalendar=" in timer_text
        # a calendar timer takes no startup delay and no monotonic cadence (#2059)
        assert "OnActiveSec" not in timer_text and "OnUnitActiveSec" not in timer_text

        # A daily timer (no weekday in its OnCalendar) gets no launchd Weekday.
        plist_text = (timers_dir / "com.test.reload-fleet.plist").read_text()
        assert "<key>Weekday</key>" not in plist_text

    def test_key_check_runs_the_cli_every_hour_in_its_slot(self, tmp_path):
        """The key check is the CLI's private tick, hourly, at a second of its
        own in the fleet's band, with no random delay (#3400)."""
        from claudlobby.composer import compose_fleet_timers

        paths = self._paths(tmp_path)
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")
        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        svc = (timers_dir / "com.test.creds-check.service").read_text()
        command = shlex.split(next(line.removeprefix("ExecStart=") for line in svc.splitlines()
                                   if line.startswith("ExecStart=")))
        assert command[-2:] == ["_creds-check-tick", "test-fleet"]
        assert not (paths.package.runtime_native / "creds-check.sh").exists()
        timer = (timers_dir / "com.test.creds-check.timer").read_text()
        assert "RandomizedDelaySec" not in timer
        assert "OnCalendar=*-*-* *:25:" in timer

    def test_all_default_timers_generated(self, tmp_path):
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")

        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        for name in [
            "fleet-pulse",
            "keepalive",
            "log-rotation",
            "creds-check",
            "reload-fleet",
            "connector-copies",
            "weekly-worker-restart",
        ]:
            assert (timers_dir / f"com.test.{name}.service").is_file()
            assert (timers_dir / f"com.test.{name}.timer").is_file()
            assert (timers_dir / f"com.test.{name}.plist").is_file()

    def test_reload_fleet_daily_timer(self, tmp_path):
        # Mechanism 1 of the fleet update lifecycle: a daily, calendar-scheduled
        # Selected CLI refreshes plugins without composing or enrolling units.
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")

        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        svc = timers_dir / "com.test.reload-fleet.service"
        timer = timers_dir / "com.test.reload-fleet.timer"
        assert svc.is_file()
        assert timer.is_file()
        assert "reload-fleet.sh" in svc.read_text()
        assert "CLAUDLOBBY_NATIVE_DIR" in svc.read_text()
        # Daily cadence is a systemd OnCalendar expression, not an interval.
        assert "OnCalendar=" in timer.read_text()

    def test_timer_units_pin_working_directory_to_root(self, tmp_path):
        """Timer units pin WorkingDirectory=<root> (systemd + launchd twin) so
        jobs never depend on the supervisor's spawn cwd."""
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")

        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        svc_text = (timers_dir / "com.test.reload-fleet.service").read_text()
        assert f"WorkingDirectory={root}" in svc_text
        plist_text = (timers_dir / "com.test.reload-fleet.plist").read_text()
        assert f"<key>WorkingDirectory</key>\n  <string>{root}</string>" in plist_text

    def test_weekly_worker_restart_timer(self, tmp_path):
        """The weekly worker-restart timer composes with a weekday OnCalendar and
        its script lands in the service ExecStart."""
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")

        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())

        timer = timers_dir / "com.test.weekly-worker-restart.timer"
        svc = timers_dir / "com.test.weekly-worker-restart.service"
        assert timer.is_file()
        assert svc.is_file()
        assert "OnCalendar=Sun *-*-* 05:00:00" in timer.read_text()
        svc_text = svc.read_text()
        assert "weekly-worker-restart.sh" in svc_text
        assert "Type=oneshot" in svc_text

        # On macOS the launchd plist must also encode the weekday, else a weekly
        # schedule silently fires daily at 05:00. Sunday -> launchd Weekday 0.
        plist_text = (timers_dir / "com.test.weekly-worker-restart.plist").read_text()
        assert "<key>StartCalendarInterval</key>" in plist_text
        assert "<key>Weekday</key>\n    <integer>0</integer>" in plist_text
        assert "<key>Hour</key>\n    <integer>5</integer>" in plist_text


# ---------------------------------------------------------------------------
# Paths.runtime_fleet
# ---------------------------------------------------------------------------


class TestPathsRuntimeFleet:
    def test_runtime_fleet_property(self, tmp_path):
        paths = Paths(root=tmp_path, package=source_package())
        assert paths.runtime_fleet == tmp_path / "runtime" / "fleet"

    def test_runtime_fleet_with_overlay(self, tmp_path):
        fleet_dir = tmp_path / "local" / "myfleet"
        fleet_dir.mkdir(parents=True)
        paths = Paths(root=tmp_path, fleet_dir=fleet_dir, package=source_package())
        assert paths.runtime_fleet == fleet_dir / "runtime" / "fleet"


# ---------------------------------------------------------------------------
# Phase 1: system.yaml host:/defaults: structure + jobs 3-layer merge
# ---------------------------------------------------------------------------

_NO_OVERRIDE_FLEET = """
fleet:
  name: test-fleet
  manager: worker
  service_prefix: com.test
  bots:
    worker:
      expertise: [eng]
"""

_ALL_JOB_NAMES = {
    "fleet-pulse",
    "keepalive",
    "log-rotation",
    "creds-check",
    "reload-fleet",
    "connector-copies",
    "weekly-worker-restart",
    "data-sweep",
    "task-recheck",
    "manager-checkin",
    "session-export",
}


def _default_merged(**overrides):
    """merged_defaults carrying the system default jobs + observability, as
    ``load_fleet`` produces post-Phase-1 (``compose_fleet_timers`` reads
    ``merged['jobs']``). Test helper for the direct-compose unit tests."""
    section = _load_system_defaults().get("defaults", {})
    merged = {
        "jobs": section.get("jobs", {}),
        "observability": section.get("observability", {}),
    }
    merged.update(overrides)
    return merged


class TestSystemYamlStructure:
    def test_host_and_defaults_sections(self):
        raw = _load_system_defaults()
        assert "host" in raw, "system.yaml must declare a host: section"
        assert "defaults" in raw, "system.yaml must declare a defaults: section"
        d = raw["defaults"]
        assert "hooks" in d
        assert "observability" in d
        assert "jobs" in d
        for name in _ALL_JOB_NAMES:
            assert name in d["jobs"], f"{name} missing from defaults.jobs"

    # host.jobs are host-global singletons, enrolled once by setup-system under
    # a fixed claudlobby-<name> identity, the daily ones persistent with 10-min
    # jitter. claude-update stages the Claude binary (semantics of the retired
    # self-generating installer); notify-behind is the F5 source-currency nudge
    # (read-only — the auto-pull is a decoupled opt-in follow-up).
    @pytest.mark.parametrize(
        "job,script,schedule",
        [
            ("claude-update", "update-claude-code.sh", "*-*-* 04:00:00"),
            ("notify-behind", "notify-behind.sh", "*-*-* 08:00:00"),
            ("fleet-memory-check", "fleet-memory-check.sh", "*-*-* 05:30:00"),
            (
                "orphan-browser-reaper",
                "orphan-browser-reaper.sh",
                "*-*-* 05:45:00",
            ),
        ],
    )
    def test_host_jobs_declared(self, job, script, schedule):
        from claudlobby.config import load_host_jobs

        jobs = load_host_jobs()
        assert job in jobs
        cfg = jobs[job]
        assert cfg["script"].endswith(script)
        assert cfg["schedule"] == schedule
        assert cfg["persistent"] is True
        assert cfg["randomized_delay"] == 600

    def test_data_sweep_declared_with_purge_args(self):
        # The default fleet job PURGES (30-day default); a fleet overrides
        # retention by overriding the job's script line (jobs merge by name).
        jobs = _load_system_defaults()["defaults"]["jobs"]
        ds = jobs["data-sweep"]
        assert ds["script"].endswith("data-sweep.sh --purge")
        assert ds["schedule"].startswith("Sat ")


class TestResolveSystemYaml:
    def test_returns_system_yaml_when_present(self, tmp_path):
        from claudlobby.config import _resolve_system_yaml

        (tmp_path / "system.yaml").write_text("defaults: {}\n")
        assert _resolve_system_yaml(tmp_path).name == "system.yaml"

    def test_none_when_absent(self, tmp_path):
        from claudlobby.config import _resolve_system_yaml

        assert _resolve_system_yaml(tmp_path) is None

    def test_fail_loud_on_stale_system_defaults_yaml(self, tmp_path):
        # A lingering system_defaults.yaml (the file was renamed to system.yaml)
        # must fail loud, not be silently ignored — silence would drop every
        # default hook / observability / job.
        from claudlobby.config import _resolve_system_yaml

        (tmp_path / "system_defaults.yaml").write_text("hooks: {}\n")
        with pytest.raises(RuntimeError, match="system.yaml"):
            _resolve_system_yaml(tmp_path)


class TestJobsThreeLayerMerge:
    def test_jobs_merge_is_passthrough_not_dedup(self):
        # jobs merge by name via passthrough/shallow-spread: a fleet entry
        # overrides the system entry of the same name; SIBLINGS are preserved
        # (NOT dropped, as a wholesale "fleet wins" or hook-style dedup would).
        system = {"jobs": {"a": {"interval": 1}, "b": {"interval": 2}}}
        defaults = {"jobs": {"b": {"interval": 20}}}
        merged = _merge_system_into_defaults(system, defaults)
        assert merged["jobs"] == {"a": {"interval": 1}, "b": {"interval": 20}}

    def test_job_entry_fields_spread_not_replaced(self):
        # A one-line fleet toggle must overlay the system entry's fields, not
        # replace the entry wholesale — `{enroll: true}` opts in WITHOUT
        # re-declaring script/schedule (else the composed unit loses its
        # ExecStart).
        system = {
            "jobs": {"w": {"enroll": False, "script": "w.sh", "schedule": "daily"}}
        }
        defaults = {"jobs": {"w": {"enroll": True}}}
        merged = _merge_system_into_defaults(system, defaults)
        assert merged["jobs"]["w"] == {
            "enroll": True,
            "script": "w.sh",
            "schedule": "daily",
        }

    def test_load_fleet_threads_system_jobs_into_merged(self, tmp_path):
        root = tmp_path / "claudlobby"
        _fleet, merged = load_fleet(_write_fleet(root, _NO_OVERRIDE_FLEET))
        assert set(merged["jobs"]) == _ALL_JOB_NAMES

    def test_partial_override_preserves_siblings(self, tmp_path):
        root = tmp_path / "claudlobby"
        _fleet, merged = load_fleet(
            _write_fleet(
                root,
                """
fleet:
  name: test-fleet
  manager: worker
  service_prefix: com.test
  defaults:
    jobs:
      keepalive:
        script: "$CLAUDLOBBY_NATIVE_DIR/keepalive-all.sh"
        interval: 30
        type: oneshot
  bots:
    worker:
      expertise: [eng]
""",
            )
        )
        # keepalive overridden, all five system siblings preserved
        assert set(merged["jobs"]) == _ALL_JOB_NAMES
        assert merged["jobs"]["keepalive"]["interval"] == 30

    def test_timers_off_zeroes_jobs(self, tmp_path):
        root = tmp_path / "claudlobby"
        _fleet, merged = load_fleet(
            _write_fleet(
                root,
                """
fleet:
  name: test-fleet
  manager: worker
  service_prefix: com.test
  system_defaults:
    timers: false
  bots:
    worker:
      expertise: [eng]
""",
            )
        )
        assert merged.get("jobs", {}) == {}


class TestJobsComposition:
    def _compose(self, tmp_path, fleet_yaml):
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        fleet, merged = load_fleet(_write_fleet(root, fleet_yaml))
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        return compose_fleet_timers(fleet, paths, merged)

    def test_byte_identical_units_no_override(self, tmp_path):
        # A fleet with NO jobs override composes exactly the system default job
        # units — same names + content as the pre-Phase-1 fleet_timers — WITH
        # ONE EXCEPTION: manager-checkin is leaf-manager-gated (PR4 task 3,
        # #1569), and _NO_OVERRIDE_FLEET has only its declared manager,
        # with no local worker, so it composes no unit for that job. See
        # TestManagerCheckinJobGate for the gate's own dedicated coverage.
        timers_dir = self._compose(tmp_path, _NO_OVERRIDE_FLEET)
        for name in _ALL_JOB_NAMES - {"manager-checkin"}:
            assert (timers_dir / f"com.test.{name}.service").is_file()
            assert (timers_dir / f"com.test.{name}.timer").is_file()
            assert (timers_dir / f"com.test.{name}.plist").is_file()
        for ext in ("service", "timer", "plist"):
            assert not (timers_dir / f"com.test.manager-checkin.{ext}").is_file()
        # keepalive's static 60 s interval: a second of every minute
        assert "OnCalendar=*-*-* *:*:" in (timers_dir / "com.test.keepalive.timer").read_text()
        # interval_from resolves end-to-end (observability.pulse_interval = 300)
        assert (
            "OnCalendar=*-*-* *:00/5:" in (timers_dir / "com.test.fleet-pulse.timer").read_text()
        )
        # weekly calendar expression unchanged
        assert (
            "OnCalendar=Sun *-*-* 05:00:00"
            in (timers_dir / "com.test.weekly-worker-restart.timer").read_text()
        )

    def test_partial_override_still_emits_siblings(self, tmp_path):
        timers_dir = self._compose(
            tmp_path,
            """
fleet:
  name: test-fleet
  manager: worker
  service_prefix: com.test
  defaults:
    jobs:
      keepalive:
        script: "$CLAUDLOBBY_NATIVE_DIR/keepalive-all.sh"
        interval: 30
        type: oneshot
  bots:
    worker:
      expertise: [eng]
""",
        )
        keepalive = (timers_dir / "com.test.keepalive.timer").read_text()
        # the override sets the cadence; the packaged startup delay merges in beside it
        assert "OnUnitActiveSec=30" in keepalive and "OnActiveSec=60" in keepalive
        assert (timers_dir / "com.test.fleet-pulse.service").is_file()
        assert (timers_dir / "com.test.reload-fleet.service").is_file()

    def test_generate_and_diff_compose_identical_units(self, tmp_path):
        # generate (default output_dir) and diff (output_dir redirect) must
        # compose byte-identical job units from the same merged['jobs'] source
        # — guards a bb02d56-class generate-vs-diff divergence.
        import tempfile

        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        fleet, merged = load_fleet(_write_fleet(root, _NO_OVERRIDE_FLEET))
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))

        gen_dir = compose_fleet_timers(fleet, paths, merged)
        gen = {f.name: f.read_text() for f in sorted(gen_dir.iterdir())}

        with tempfile.TemporaryDirectory() as td:
            diff_dir = compose_fleet_timers(fleet, paths, merged, output_dir=Path(td))
            dd = {f.name: f.read_text() for f in sorted(diff_dir.iterdir())}

        assert gen == dd


# ---------------------------------------------------------------------------
# Host timer generation (system.yaml host.jobs)
# ---------------------------------------------------------------------------


class TestComposeHostTimers:
    def _paths(self, tmp_path):
        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        return Paths(root=root, fleet_dir=root, package=git_package(root))

    @pytest.mark.parametrize(
        "job,script,schedule",
        [
            ("claude-update", "update-claude-code.sh", "*-*-* 04:00:00"),
            ("notify-behind", "notify-behind.sh", "*-*-* 08:00:00"),
            ("fleet-memory-check", "fleet-memory-check.sh", "*-*-* 05:30:00"),
            (
                "orphan-browser-reaper",
                "orphan-browser-reaper.sh",
                "*-*-* 05:45:00",
            ),
        ],
    )
    def test_emits_host_job_units(self, tmp_path, job, script, schedule):
        from claudlobby.composer import compose_host_timers

        paths = self._paths(tmp_path)
        timers_dir = compose_host_timers(paths)
        assert timers_dir == paths.root / "runtime" / "_host" / "timers"

        svc = timers_dir / f"claudlobby-{job}.service"
        timer = timers_dir / f"claudlobby-{job}.timer"
        plist = timers_dir / f"claudlobby-{job}.plist"
        assert svc.is_file()
        assert timer.is_file()
        assert plist.is_file()

        svc_text = svc.read_text()
        # Host scope: no fleet arg on ExecStart, no CLAUDLOBBY_FLEET env.
        command = shlex.split(next(line.removeprefix("ExecStart=") for line in svc_text.splitlines()
                                   if line.startswith("ExecStart=")))
        assert command == [str(paths.package.installation.cli), "--root", str(paths.root),
                           "_native", "--unit", f"claudlobby-{job}", "--phase", "producers",
                           "--mode", "oneshot", "--", str(paths.package.runtime_native / script)]
        assert "CLAUDLOBBY_FLEET" not in svc_text

        timer_text = timer.read_text()
        assert f"OnCalendar={schedule}" in timer_text
        assert "Persistent=true" in timer_text
        assert "RandomizedDelaySec=600" in timer_text

        plist_text = plist.read_text()
        assert f"<string>claudlobby-{job}</string>" in plist_text
        assert "CLAUDLOBBY_FLEET" not in plist_text
        # systemd-only knobs never leak into the plist.
        assert "Persistent" not in plist_text
        assert "RandomizedDelay" not in plist_text

    def test_no_jobs_no_dir(self, tmp_path, monkeypatch):
        import claudlobby.composer as composer_mod

        monkeypatch.setattr(composer_mod, "load_host_jobs", lambda: {})
        paths = self._paths(tmp_path)
        timers_dir = composer_mod.compose_host_timers(paths)
        assert not timers_dir.exists()

    def test_output_dir_redirect_matches_default(self, tmp_path):
        # host-timers must stay single-sourced: a redirected compose (the
        # diff-style path) emits byte-identical units to the default one.
        from claudlobby.composer import compose_host_timers

        paths = self._paths(tmp_path)
        default_dir = compose_host_timers(paths)
        redirect_dir = compose_host_timers(paths, output_dir=tmp_path / "redirect")
        default = {f.name: f.read_text() for f in sorted(default_dir.iterdir())}
        redirect = {f.name: f.read_text() for f in sorted(redirect_dir.iterdir())}
        assert default == redirect

    def test_data_sweep_execstart_args_then_fleet(self, tmp_path):
        # script-with-args composes as ExecStart=<script> --purge <fleet> —
        # the arg order the script's parser contract expects (flags first,
        # positional fleet name last, appended by the composer).
        from claudlobby.composer import compose_fleet_timers

        paths = self._paths(tmp_path)
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")
        timers_dir = compose_fleet_timers(fleet, paths, _default_merged())
        svc_text = (timers_dir / "com.test.data-sweep.service").read_text()
        command = shlex.split(next(line.removeprefix("ExecStart=") for line in svc_text.splitlines()
                                   if line.startswith("ExecStart=")))
        assert command[-3:] == [str(paths.package.runtime_native / "data-sweep.sh"), "--purge", "test-fleet"]

    def test_fleet_units_knobs_match_declarations(self, tmp_path):
        # Guard: persistent/randomized_delay appear in a fleet unit IFF the
        # job declares them — undeclared jobs must not silently grow host
        # knobs, and a declared one must not lose them (no fleet job declares
        # one today; the host jobs do).
        from claudlobby.composer import compose_fleet_timers

        paths = self._paths(tmp_path)
        fleet = FleetConfig(manager="lead", bots={"lead": BotConfig(bot_id="lead", name="lead", expertise=[])}, name="test-fleet", service_prefix="com.test")
        merged = _default_merged()
        timers_dir = compose_fleet_timers(fleet, paths, merged)
        units = list(timers_dir.glob("*.timer"))
        assert units
        for unit in units:
            job = unit.name.removeprefix("com.test.").removesuffix(".timer")
            cfg = merged["jobs"].get(job, {})
            text = unit.read_text()
            assert ("Persistent=" in text) == bool(cfg.get("persistent")), job
            assert ("RandomizedDelaySec=" in text) == bool(
                cfg.get("randomized_delay")
            ), job


# ---------------------------------------------------------------------------
# DORMANT manifest (F4: composed-but-dormant opt-in jobs)
# ---------------------------------------------------------------------------


class TestDormantManifest:
    def _compose(self, tmp_path, merged):
        from claudlobby.composer import compose_fleet_timers
        from claudlobby.config import BotConfig, TeamConfig

        root = tmp_path / "claudlobby"
        root.mkdir()
        (root / "lib").mkdir()
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        # manager-checkin (PR4 task 3, #1569) is leaf-manager-gated: a fleet
        # with no leaf manager composes no unit for it at all, which would
        # make this class's dormancy-manifest assertions about that job
        # vacuous. lead/worker gives the fleet exactly one leaf manager so
        # manager-checkin keeps demonstrating composed-but-dormant, same as
        # weekly-worker-restart beside it — this class is about the DORMANT
        # manifest mechanism, not leaf-manager topology, so the shape is
        # chosen to keep that mechanism exercised.
        fleet = FleetConfig(manager="lead",
            name="test-fleet",
            service_prefix="com.test",
            bots={
                "lead": BotConfig(bot_id="lead", name="lead", expertise=["orchestration"]),
                "worker": BotConfig(bot_id="worker", name="worker", expertise=["eng"]),
            },
            teams={"eng": TeamConfig(name="eng", manager="lead", workers=["worker"])},
        )
        return compose_fleet_timers(fleet, paths, merged)

    def test_manifest_lists_enroll_false_jobs(self, tmp_path):
        timers_dir = self._compose(tmp_path, _default_merged())
        manifest = (timers_dir / "DORMANT").read_text()
        entries = [
            line for line in manifest.splitlines() if line and not line.startswith("#")
        ]
        # task-recheck left this list in chunk N — the reaction the target
        # workflow is for ships enrolled. weekly-worker-restart stays: it
        # bounces live worker sessions, and long-running context is the thing
        # this system exists to keep. manager-checkin (PR 2 chunk 2) joins it
        # for its own reason — model spend per beat, not doubt about the
        # behaviour. _write_timers_manifest sorts the manifest, so the order
        # here is alphabetical, not declaration order.
        assert entries == ["com.test.manager-checkin",
                           "com.test.weekly-worker-restart"]
        # Composed-but-dormant: the units are still emitted (F4 lock).
        assert (timers_dir / "com.test.weekly-worker-restart.timer").is_file()
        assert (timers_dir / "com.test.weekly-worker-restart.service").is_file()
        assert (timers_dir / "com.test.manager-checkin.timer").is_file()
        assert (timers_dir / "com.test.manager-checkin.service").is_file()

    def test_fleet_enroll_true_clears_dormant_entry(self, tmp_path):
        merged = _default_merged()
        jobs = dict(merged["jobs"])
        jobs["weekly-worker-restart"] = {
            **jobs["weekly-worker-restart"],
            "enroll": True,
        }
        merged = {**merged, "jobs": jobs}
        timers_dir = self._compose(tmp_path, merged)
        manifest = (timers_dir / "DORMANT").read_text()
        entries = [
            line for line in manifest.splitlines() if line and not line.startswith("#")
        ]
        # weekly-worker-restart is gone from the list; manager-checkin is
        # untouched here and stays at its own default (enroll: false), so
        # the list is not empty — only the one job this test armed left it.
        assert entries == ["com.test.manager-checkin"]
        # Still composed, of course.
        assert (timers_dir / "com.test.weekly-worker-restart.timer").is_file()


# ---------------------------------------------------------------------------
# manager-checkin's compose-time job gate (PR4 task 3, #1569, controller
# correction 5): the fleet-job emitter skips `manager-checkin` entirely for a
# fleet with NO leaf manager (`fleet.leaf_manager_bots()` empty) — not even a
# dormant unit, because its manager has no local workers to route. A fleet
# whose leaf manager disappears between generates must not leave a STALE
# unit on disk that a later `enroll: true` activation would
# enroll for real.
# ---------------------------------------------------------------------------


class TestManagerCheckinJobGate:
    _NO_LEAF_MANAGER = """
fleet:
  name: test-fleet
  manager: worker
  service_prefix: com.test
  bots:
    worker:
      expertise: [eng]
"""

    _WITH_LEAF_MANAGER = """
fleet:
  name: test-fleet
  manager: lead
  service_prefix: com.test
  teams:
    eng:
      manager: lead
      workers: [worker]
  bots:
    lead:
      expertise: [eng]
    worker:
      expertise: [eng]
"""

    # The "worker removed" fleet, same bot id (`lead`), same fleet name +
    # service_prefix, no team any more — the exact "remove the worker" shape
    # correction 5 names, composed into the SAME output dir as
    # _WITH_LEAF_MANAGER above.
    _LEAF_MANAGER_WORKER_REMOVED = """
fleet:
  name: test-fleet
  manager: lead
  service_prefix: com.test
  bots:
    lead:
      expertise: [eng]
"""

    # Same "worker removed" shape as above, plus system_defaults.timers:
    # false — so compose_fleet_timers's early return (`not emit_defaults and
    # not sweep_on and not briefing_on`) fires too. No sweep, no briefing
    # bot declared either: every OTHER reason to touch the timers dir is
    # off, which is exactly what item 1g needs to isolate the prune block.
    _NO_LEAF_MANAGER_TIMERS_OFF = """
fleet:
  name: test-fleet
  manager: lead
  service_prefix: com.test
  system_defaults:
    timers: false
  bots:
    lead:
      expertise: [eng]
"""

    def _compose(self, tmp_path, fleet_yaml, *, root=None):
        from claudlobby.composer import compose_fleet_timers

        root = root if root is not None else tmp_path / "claudlobby"
        fleet, merged = load_fleet(_write_fleet(root, fleet_yaml))
        paths = Paths(root=root, fleet_dir=root, package=git_package(root))
        return compose_fleet_timers(fleet, paths, merged)

    def test_a_fleet_with_no_leaf_manager_composes_no_manager_checkin_unit(
        self, tmp_path
    ):
        timers_dir = self._compose(tmp_path, self._NO_LEAF_MANAGER)
        for ext in ("service", "timer", "plist"):
            assert not (timers_dir / f"com.test.manager-checkin.{ext}").is_file()
        dormant = (timers_dir / "DORMANT").read_text().splitlines()
        assert "com.test.manager-checkin" not in dormant
        # every OTHER default job composes exactly as it always has —
        # the gate is scoped to manager-checkin alone.
        assert (timers_dir / "com.test.task-recheck.timer").is_file()
        assert (timers_dir / "com.test.keepalive.timer").is_file()
        assert "com.test.weekly-worker-restart" in dormant

    def test_a_fleet_with_a_leaf_manager_composes_it_dormant(self, tmp_path):
        """Positive control for the test above: the SAME job, the ONLY
        difference being a fleet shape that has a leaf manager to receive
        it — composes exactly as it did before this task (dormant, per
        system.yaml's own enroll: false)."""
        timers_dir = self._compose(tmp_path, self._WITH_LEAF_MANAGER)
        for ext in ("service", "timer", "plist"):
            assert (timers_dir / f"com.test.manager-checkin.{ext}").is_file()
        assert (
            "com.test.manager-checkin"
            in (timers_dir / "DORMANT").read_text().splitlines()
        )

    def test_losing_the_last_leaf_manager_prunes_the_stale_unit(self, tmp_path):
        root = tmp_path / "claudlobby"
        timers_dir = self._compose(tmp_path, self._WITH_LEAF_MANAGER, root=root)
        for ext in ("service", "timer", "plist"):
            assert (timers_dir / f"com.test.manager-checkin.{ext}").is_file()
        assert (
            "com.test.manager-checkin"
            in (timers_dir / "DORMANT").read_text().splitlines()
        )
        # Every sibling unit's CONTENT before the re-compose, keyed by name —
        # the gate must not so much as rewrite a byte of another job's unit.
        siblings_before = {
            p.name: p.read_text()
            for p in timers_dir.iterdir()
            if p.name != "DORMANT" and not p.name.startswith("com.test.manager-checkin.")
        }
        assert siblings_before  # sanity: there ARE siblings to compare

        # Re-compose the SAME output dir after removing the worker (lead
        # keeps its bot id and manager role) — no leaf manager remains.
        self._compose(tmp_path, self._LEAF_MANAGER_WORKER_REMOVED, root=root)

        for ext in ("service", "timer", "plist"):
            assert not (timers_dir / f"com.test.manager-checkin.{ext}").is_file()
        assert (
            "com.test.manager-checkin"
            not in (timers_dir / "DORMANT").read_text().splitlines()
        )
        siblings_after = {
            p.name: p.read_text()
            for p in timers_dir.iterdir()
            if p.name != "DORMANT" and not p.name.startswith("com.test.manager-checkin.")
        }
        assert siblings_after == siblings_before

    def test_losing_the_last_leaf_manager_logs_each_pruned_file(
        self, tmp_path, caplog
    ):
        """Fix round 1, item 1: the prune speaks. `_prune_host_units` (the
        composer's other prune) logs every unlink; this one silently
        discarded its own return value. One INFO line per removed file,
        naming the file and WHY (no leaf manager left to receive it)."""
        root = tmp_path / "claudlobby"
        self._compose(tmp_path, self._WITH_LEAF_MANAGER, root=root)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="claudlobby.composer"):
            self._compose(tmp_path, self._LEAF_MANAGER_WORKER_REMOVED, root=root)
        pruned = [
            r.message for r in caplog.records if "manager-checkin" in r.message
        ]
        assert len(pruned) == 3, pruned  # .service, .timer, .plist
        for ext in ("service", "timer", "plist"):
            assert any(
                f"com.test.manager-checkin.{ext}" in m for m in pruned
            ), pruned
        assert all("no leaf manager" in m for m in pruned), pruned

    def test_a_fleet_that_never_had_the_unit_prunes_silently(
        self, tmp_path, caplog
    ):
        """The other half: nothing to prune, nothing logged — nothing exists
        for this fleet to have ever composed manager-checkin's units."""
        with caplog.at_level(logging.INFO, logger="claudlobby.composer"):
            self._compose(tmp_path, self._NO_LEAF_MANAGER)
        pruned = [
            r.message for r in caplog.records if "manager-checkin" in r.message
        ]
        assert not pruned, pruned

    def test_the_prune_runs_even_when_every_other_reason_to_compose_is_off(
        self, tmp_path
    ):
        """Fix wave B item 1g — the named candidate mutant. The
        leaf-manager-gated prune (composer.py, `compose_fleet_timers`) sits
        BEFORE `if not emit_defaults and not sweep_on and not briefing_on:
        ... return timers_dir` — deliberately, so a fleet that loses its
        last leaf manager still gets its stale manager-checkin units
        removed even when every OTHER reason to touch the timers dir is
        off (system_defaults.timers: false here, plus no sweep and no
        briefing bot in either shape). Moving the prune block below that
        early return makes this fail: the return would fire first and the
        stale units would survive."""
        root = tmp_path / "claudlobby"
        timers_dir = self._compose(tmp_path, self._WITH_LEAF_MANAGER, root=root)
        for ext in ("service", "timer", "plist"):
            assert (timers_dir / f"com.test.manager-checkin.{ext}").is_file()

        self._compose(tmp_path, self._NO_LEAF_MANAGER_TIMERS_OFF, root=root)

        for ext in ("service", "timer", "plist"):
            assert not (timers_dir / f"com.test.manager-checkin.{ext}").is_file()


# ---------------------------------------------------------------------------
# The opt-out surface (PR4 task 3, #1569, controller correction 7):
# `fleet.system_defaults.protocols: false` must remove the leaf-manager
# default AND — through Task 1's requires: union, which is fed by the
# EFFECTIVE protocol set — the skill it brings and that skill's grants.
# Asserted at the COMPOSED ARTIFACT (CLAUDE.md, the skill symlink,
# settings.local.json), never only at the resolver: a resolver-level pass
# proves the union computes the right list, not that the composer actually
# withheld the file/symlink/grant it names.
# ---------------------------------------------------------------------------


def _write_checkin_library_for_opt_out_tests(fleet_dir: Path) -> None:
    """Copy the REAL checkin protocol + skill into the fixture's library —
    tests/test_checkin_library.py's precedent, repeated here rather than
    imported: this file's own convention is a local helper per file, not a
    cross-file shared one (test_leaf_manager_role.py, test_requires_linking.py
    each keep their own copy too)."""
    import shutil

    repo = Path(__file__).resolve().parent.parent
    shutil.copy(
        repo / "library" / "protocols" / "checkin.md",
        fleet_dir / "library" / "protocols" / "checkin.md",
    )
    dst = fleet_dir / "library" / "skills" / "checkin"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(repo / "library" / "skills" / "checkin", dst)


def _coordinator_for_opt_out_tests(fleet_dir: Path):
    """A separate coordinator fleet uses the same fixture library and template."""
    import shutil

    root = fleet_dir.parent / "coordinator"
    root.mkdir()
    shutil.copytree(fleet_dir / "library", root / "library")
    shutil.copytree(fleet_dir / "templates", root / "templates")
    manifest = root / "fleet.yaml"
    manifest.write_text(
        "fleet:\n  name: coordinator\n  manager: coord\n"
        "  service_prefix: com.coordinator\n  bots:\n"
        "    coord:\n      expertise: [orchestration]\n      manages: [lead]\n"
    )
    fleet, _md = load_fleet(manifest)
    return fleet, Paths(root=root, fleet_dir=root, package=git_package(root))


class TestLeafManagerCheckinOptOut:
    def _checkin_state(self, fleet, paths, bot_id: str) -> dict[str, bool]:
        """Compose *bot_id* for real and read back the three composed
        artifacts a leaf manager's check-in equipment touches."""
        from claudlobby.composer import compose_bot

        compose_bot(fleet.bots[bot_id], fleet, paths, log=lambda m: None)
        bot_dir = paths.bot_runtime(bot_id)
        md = (bot_dir / "CLAUDE.md").read_text()
        link = bot_dir / ".claude" / "skills" / "checkin"
        settings = json.loads(
            (bot_dir / ".claude" / "settings.local.json").read_text()
        )
        allow = settings["permissions"]["allow"]
        return {
            "section": "Silence is the default" in md,
            "skill": (link / "SKILL.md").is_file(),  # a translated copy since #3312
            "grant": "Skill(checkin)" in allow,
        }

    def test_protocols_false_removes_the_leaf_manager_default(
        self, fleet_dir, monkeypatch
    ):
        monkeypatch.setenv("TELEGRAM_TOKEN_LEAD", "123:abc")
        monkeypatch.setenv("TELEGRAM_TOKEN_WORKER1", "456:def")
        install_real_template(fleet_dir)
        _write_checkin_library_for_opt_out_tests(fleet_dir)
        text = (fleet_dir / "fleet.yaml").read_text().replace(
            "fleet:\n  name: test-fleet\n",
            "fleet:\n  name: test-fleet\n  system_defaults:\n    protocols: false\n",
            1,
        )
        (fleet_dir / "fleet.yaml").write_text(text)
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        paths = Paths(root=fleet_dir, fleet_dir=fleet_dir, package=git_package(fleet_dir))
        # the opt-out is the ONLY thing that changed — lead is still a leaf
        # manager; it is simply not EQUIPPED, because the default that would
        # equip it is switched off fleet-wide.
        assert "lead" in fleet.leaf_manager_bots()

        got = self._checkin_state(fleet, paths, "lead")
        assert got == {"section": False, "skill": False, "grant": False}, got

    def test_the_same_fleet_with_no_opt_out_equips_only_the_leaf_manager(
        self, fleet_dir, monkeypatch
    ):
        """The contrasting positive, in the SAME file as the opt-out it is
        the baseline for: a leaf manager with no opt-out gets the section,
        the skill AND the grant; its worker and a separate singleton
        coordinator fleet get none of the three."""
        monkeypatch.setenv("TELEGRAM_TOKEN_LEAD", "123:abc")
        monkeypatch.setenv("TELEGRAM_TOKEN_WORKER1", "456:def")
        install_real_template(fleet_dir)
        _write_checkin_library_for_opt_out_tests(fleet_dir)
        coordinator, coordinator_paths = _coordinator_for_opt_out_tests(fleet_dir)
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        paths = Paths(root=fleet_dir, fleet_dir=fleet_dir, package=git_package(fleet_dir))
        assert fleet.leaf_manager_bots() == {"lead"}

        lead_got = self._checkin_state(fleet, paths, "lead")
        assert lead_got == {"section": True, "skill": True, "grant": True}, lead_got

        assert coordinator.manager_bots() == {"coord"}
        assert coordinator.leaf_manager_bots() == set()
        coord_got = self._checkin_state(coordinator, coordinator_paths, "coord")
        assert coord_got == {
            "section": False, "skill": False, "grant": False,
        }, coord_got

        worker_got = self._checkin_state(fleet, paths, "worker-1")
        assert worker_got == {
            "section": False, "skill": False, "grant": False,
        }, worker_got


@pytest.fixture(scope="module")
def startup_delay_units(tmp_path_factory):
    """The default fleet's and the host's timers, composed once for TestTimerStartupDelay."""
    from claudlobby.composer import compose_fleet_timers, compose_host_timers

    base = tmp_path_factory.mktemp("startup-delay")
    root = base / "claudlobby"
    fleet, merged = load_fleet(_write_fleet(root, _NO_OVERRIDE_FLEET))
    fleet_timers = compose_fleet_timers(fleet, Paths(root=root, fleet_dir=root, package=git_package(root)), merged)
    host = base / "host"
    host.mkdir()
    (host / "lib").mkdir()
    return fleet_timers, compose_host_timers(Paths(root=host, fleet_dir=host, package=git_package(host)))


class TestTimerStartupDelay:
    """An interval job whose interval divides an hour or a day is anchored to the
    clock (OnCalendar=, #1654) at its startup_delay into each cycle, rounded down
    to the minute. Any other counts its first run from its own start (OnActiveSec=,
    #2059) and keeps its cadence with OnUnitActiveSec=. A past OnBootSec= or
    OnStartupSec= point fires a timer at once (systemd.timer(5)), and an
    activation restarts every timer."""

    # job: (startup delay, interval, its anchor's start in slot 0), as system.yaml ships them
    PACKAGED = {
        "keepalive": (60, 60, "*-*-* *:*:"),
        "fleet-pulse": (330, 300, "*-*-* *:00/5:"),
        "task-recheck": (945, 21600, "*-*-* 00/6:15:"),
        "log-rotation": (1230, 86400, "*-*-* 00:20:"),
    }
    OVERRIDE = """
fleet:
  name: test-fleet
  manager: worker
  service_prefix: com.test
  defaults:
    jobs:
      task-recheck:
        startup_delay: {delay}
  bots:
    worker:
      expertise: [eng]
"""

    def test_no_composed_timer_counts_from_boot(self, startup_delay_units):
        timers = [t for d in startup_delay_units for t in sorted(d.glob("*.timer"))]
        assert timers, "nothing composed: the check would pass vacuously"
        for timer in timers:
            assert "OnBootSec=" not in timer.read_text(), timer.name

    @pytest.mark.parametrize("job", sorted(PACKAGED))
    def test_a_packaged_interval_job_is_anchored_at_its_startup_minute(self, startup_delay_units, job):
        _, interval, anchor = self.PACKAGED[job]
        text = (startup_delay_units[0] / f"com.test.{job}.timer").read_text()
        lines = text.splitlines()
        assert any(line.startswith(f"OnCalendar={anchor}") and line.endswith(" UTC") for line in lines), lines
        assert "AccuracySec=1" in lines and f"-- tick every {interval}s" in text, lines
        assert not any(line.startswith(("OnActiveSec=", "OnUnitActiveSec=")) for line in lines), lines

    def test_the_host_probe_takes_the_band_after_the_fleets(self, startup_delay_units):
        # This root holds no fleet under local/, so there are two slots, a fleet's and
        # the host's: the minute splits into two 30 s bands and the probe takes the second.
        lines = (startup_delay_units[1] / "claudlobby-plane-host-probe.timer").read_text().splitlines()
        assert "OnCalendar=*-*-* *:*:30 UTC" in lines

    def test_launchd_starts_an_interval_job_one_interval_after_load(self, startup_delay_units):
        """A known limitation, pinned: launchd has no first-run delay apart from the
        interval, so after each load a long-interval job waits a full interval."""
        plist = (startup_delay_units[0] / "com.test.task-recheck.plist").read_text()
        assert "<key>StartInterval</key>" in plist and "<integer>21600</integer>" in plist
        assert "RunAtLoad" not in plist

    def test_every_packaged_interval_job_names_its_startup_delay(self):
        data = _load_system_defaults()
        jobs = {**data["host"]["jobs"], **data["defaults"]["jobs"]}
        interval_jobs = {n: j for n, j in jobs.items() if "interval" in j or "interval_from" in j}
        assert interval_jobs
        assert {n for n, j in interval_jobs.items() if "startup_delay" not in j} == set()

    def test_a_packaged_schedule_names_one_time_of_day(self):
        """A job that repeats within a day takes `interval`: from a `schedule` launchd
        gets one HH:MM and at most one weekday, so there it would run once a day."""
        data = _load_system_defaults()
        schedules = {n: j["schedule"] for jobs in (data["host"]["jobs"], data["defaults"]["jobs"])
                     for n, j in jobs.items() if "schedule" in j}
        assert schedules
        one = r"((Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\*-\*-\* \d\d:\d\d:00"
        assert {n: s for n, s in schedules.items() if not re.fullmatch(one, s)} == {}

    def test_the_frequent_fleet_producers_sit_in_separate_slots_of_the_minute(self):
        # Where a job keeps the interval form (a fleet sets an interval that does not
        # divide an hour or a day), its first run after a start comes in this slot, and
        # AccuracySec=10 would merge slots under 10 s apart. An anchored job takes its
        # second from its slot's band instead (composer._calendar_seconds).
        jobs = _load_system_defaults()["defaults"]["jobs"]
        slots = {n: jobs[n]["startup_delay"] % 60
                 for n in ("keepalive", "fleet-pulse", "manager-checkin", "task-recheck")}
        for a in slots:
            for b in slots:
                if a < b:
                    gap = abs(slots[a] - slots[b])
                    assert min(gap, 60 - gap) >= 15, (a, b, slots)

    def test_a_job_without_a_startup_delay_waits_its_interval_up_to_15_minutes(self):
        from claudlobby.composer import _resolve_timer_schedule

        assert _resolve_timer_schedule({"interval": 7200}, {})["startup"] == 900
        assert _resolve_timer_schedule({"interval": 120, "startup_delay": 45}, {})["startup"] == 45

    def test_a_fleet_override_sets_its_own_startup_delay(self, tmp_path):
        from claudlobby.composer import compose_fleet_timers

        root = tmp_path / "claudlobby"
        fleet, merged = load_fleet(_write_fleet(root, self.OVERRIDE.format(delay=1800)))
        timers = compose_fleet_timers(fleet, Paths(root=root, fleet_dir=root, package=git_package(root)), merged)
        lines = (timers / "com.test.task-recheck.timer").read_text().splitlines()
        # 1800 s into each six hours: minute 30.
        assert any(line.startswith("OnCalendar=*-*-* 00/6:30:") for line in lines), lines

    @pytest.mark.parametrize("delay,warns", [(1800, False), (0, True), (7200, True)])
    def test_the_validator_bounds_a_startup_delay(self, tmp_path, delay, warns):
        from claudlobby.validator import ValidationReport, _validate_timers

        fleet, _ = load_fleet(_write_fleet(tmp_path / "claudlobby", self.OVERRIDE.format(delay=delay)))
        report = ValidationReport()
        _validate_timers(fleet, report)
        assert any("startup_delay" in w for w in report.warnings) == warns, report.warnings
