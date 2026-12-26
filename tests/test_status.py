"""Tests for claudlobby.status — fleet health dashboard."""

from __future__ import annotations

from tests.plane_setup import initialize_plane

from pathlib import Path

import json
import subprocess
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from claudlobby.status import (
    _SVC_UNDETERMINED,
    BotStatus,
    _check_launchd_service,
    _check_systemd_service,
    _health_indicator,
    _service_display,
    _heartbeat_display,
    _latest_heartbeats,
    _state_display,
    _tmux_display,
    collect_fleet_status,
    format_bot_detail,
    format_json,
    format_table,
)

REPO = Path(__file__).resolve().parent.parent


# -- Fixtures ---------------------------------------------------------------


@pytest.fixture
def mock_paths(tmp_path):
    """Create a minimal Paths-like object."""
    from tests.package_fixtures import source_package
    from claudlobby.paths import Paths

    root = tmp_path / "claudlobby"
    root.mkdir()
    (root / "library").mkdir()
    (root / "lib").symlink_to(REPO / "claudlobby/_runtime_scripts")   # the install's claudlobby/_runtime_scripts/: every reader rides the matcher's session
    fleet_dir = root / "local" / "test-fleet"
    fleet_dir.mkdir(parents=True)
    runtime = fleet_dir / "runtime" / "bots"
    runtime.mkdir(parents=True)
    return Paths(root=root, fleet_dir=fleet_dir, package=source_package())


@pytest.fixture
def mock_fleet():
    """Minimal FleetConfig with two bots."""
    from claudlobby.config import BotConfig, FleetConfig

    return FleetConfig(
        name="test-fleet",
        manager="bob",
        service_prefix="com.test",
        bots={
            "alice": BotConfig(bot_id="alice", name="alice", expertise=["eng"]),
            "bob": BotConfig(bot_id="bob", name="bob", expertise=["eng"]),
        },
    )


class TestCheckTmuxSessions:
    def test_survives_misconfigured_bot_when_fleet_name_set(
        self, mock_fleet, mock_paths, monkeypatch
    ):
        """The SSOT resolver fail-fasts on a bot with no socket while FLEET_NAME
        is set; _check_tmux_sessions must catch that and not crash the dashboard
        (the bots simply read as not-alive)."""
        from claudlobby.status import _check_tmux_sessions

        monkeypatch.setenv("FLEET_NAME", "test-fleet")
        # alice/bob have no bot.conf → resolver raises; must be caught.
        alive = _check_tmux_sessions(mock_fleet, mock_paths)
        assert alive == set()


# -- _parse_keepalive_log ----------------------------------------------------


def _land_heartbeats(root, fleet: str, bot: str, states: list[str]) -> None:
    """Heartbeat samples on a plane under `root`, oldest first, as keepalive
    lands them (one a minute, ending a minute ago)."""
    from claudlobby.plane.emit_api import emit_batch

    (root / "state" / "plane").mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    n = len(states)
    initialize_plane(root)
    out = emit_batch(root, [{"event_type": "metric_sample", "emitter": "keepalive", "fleet": fleet,
                             "occurred_at": (now - timedelta(minutes=n - i)).isoformat(),
                             "payload": {"subject_kind": "bot_instance", "subject": f"bot:{fleet}/{bot}",
                                         "metric": "bot.heartbeat", "value": {"state": st}}}
                            for i, st in enumerate(states)])
    assert all(o.status == "committed" for o in out), out


class TestLatestHeartbeats:
    """F18 closure R2b: the newest bot.heartbeat sample per bot replaces the
    keepalive.log tail (TestParseKeepaliveLog went with the file)."""

    def test_no_plane_rows(self, mock_paths):
        from tests.plane_fixtures import ro

        _land_heartbeats(mock_paths.root, "other-fleet", "zed", ["IDLE"])
        with ro(mock_paths.root) as conn:
            assert _latest_heartbeats(conn, "test-fleet") == {}          # another fleet's bot is not ours

    def test_newest_wins_across_case_variant_aliases(self, mock_paths):
        """`bot:F/ALEX` after `bot:F/alex` mints a second instance; the loop
        once let the query's LAST row win, so an older sample overwrote a newer
        one (the R2b-1 adversarial lens). The query yields the two instances in
        uid order — a hash, unknowable in advance — so the pin first learns
        which alias the query yields LAST and then lands the OLDER sample under
        it: last-row-wins must pick the stale state, newest-by-occurred the
        live one."""
        from claudlobby.plane.emit_api import emit_batch
        from claudlobby.plane.queries import LATEST_HEARTBEAT_SQL
        from tests.plane_fixtures import ro

        (mock_paths.root / "state" / "plane").mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)

        def _sample(bot, state, minutes_ago):
            return {"event_type": "metric_sample", "emitter": "keepalive", "fleet": "test-fleet",
                    "occurred_at": (now - timedelta(minutes=minutes_ago)).isoformat(),
                    "payload": {"subject_kind": "bot_instance", "subject": f"bot:test-fleet/{bot}",
                                "metric": "bot.heartbeat", "value": {"state": state}}}

        initialize_plane(mock_paths.root)
        out = emit_batch(mock_paths.root, [_sample("alex", "UNKNOWN", 30), _sample("ALEX", "UNKNOWN", 30)])
        assert all(o.status == "committed" for o in out), out
        with ro(mock_paths.root) as conn:
            order = [r["alias"].split("/")[-1] for r in conn.execute(LATEST_HEARTBEAT_SQL)
                     if r["alias"].startswith("bot:test-fleet/")]
        assert sorted(order) == ["ALEX", "alex"], order
        first, last = order
        out = emit_batch(mock_paths.root, [_sample(first, "BUSY", 1), _sample(last, "IDLE", 5)])
        assert all(o.status == "committed" for o in out), out
        with ro(mock_paths.root) as conn:
            got = _latest_heartbeats(conn, "test-fleet")
        assert set(got) == {"alex"} and got["alex"][1] == "BUSY", (order, got)

    def test_state_and_tmux_cannot_diverge_on_a_case_variant_collision(self, mock_paths):
        """#1615 review (vera): STATE and TMUX both read heartbeats now, so the
        PR's whole claim is that they cannot disagree. They could. TMUX picked
        the newest sample across case-variant aliases (the R2b-1 fix above);
        the presence path collapsed `{alias.lower(): ...}` and kept whichever
        `derive_presence`'s `sorted()` visited LAST -- an artifact of ASCII
        case, not recency. Measured divergence: TMUX=idle (correct) while
        STATE=working off a 5-minute-stale BUSY sample.

        Same construction as the sibling pin: learn which alias the query
        yields last, land the OLDER sample under it, so an order-dependent
        collapse must pick the stale one and a recency-based collapse the live
        one. Both readers are asserted, because the bug was that they differed.

        SCOPE, because a commit message once claimed more than this test does:
        it calls `derive_presence` directly and hands it a live list that is
        ALREADY lower-cased, so it pins the RECORDED half only. The live half
        is built inside `collect_fleet_status`, and reverting that lowering
        leaves this test green. `TestCollectFleetStatus::test_a_manifest_case_
        variant_cannot_diverge_state_from_tmux` is the pin for it.
        """
        from claudlobby.plane.emit_api import emit_batch
        from claudlobby.plane.queries import LATEST_HEARTBEAT_SQL
        from claudlobby.plane.presence import derive_presence
        from claudlobby.status import _presence_rows
        from tests.plane_fixtures import ro

        (mock_paths.root / "state" / "plane").mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)

        def _sample(bot, state, minutes_ago):
            return {"event_type": "metric_sample", "emitter": "keepalive", "fleet": "test-fleet",
                    "occurred_at": (now - timedelta(minutes=minutes_ago)).isoformat(),
                    "payload": {"subject_kind": "bot_instance", "subject": f"bot:test-fleet/{bot}",
                                "metric": "bot.heartbeat", "value": {"state": state}}}

        initialize_plane(mock_paths.root)
        emit_batch(mock_paths.root, [_sample("alex", "UNKNOWN", 30), _sample("ALEX", "UNKNOWN", 30)])
        with ro(mock_paths.root) as conn:
            order = [r["alias"].split("/")[-1] for r in conn.execute(LATEST_HEARTBEAT_SQL)
                     if r["alias"].startswith("bot:test-fleet/")]
        assert sorted(order) == ["ALEX", "alex"], order
        first, last = order
        emit_batch(mock_paths.root, [_sample(first, "BUSY", 1), _sample(last, "IDLE", 5)])

        with ro(mock_paths.root) as conn:
            tmux = _latest_heartbeats(conn, "test-fleet")
            rows = _presence_rows(conn, "test-fleet")

        # ONE row per bot: derive_presence can no longer emit two Presence
        # entries that a later case-folding collapse has to choose between.
        assert len(rows) == 1, rows
        live = [{"fleet": "test-fleet", "bot": "alex", "status": "up"}]
        pres = {pz.alias.lower(): pz for pz in derive_presence(rows, live, now=now)}
        verdict = pres["bot:test-fleet/alex"].presence

        assert tmux["alex"][1] == "BUSY", tmux          # TMUX: newest wins
        assert verdict == "working", (verdict, rows)    # STATE: the SAME sample
        assert (verdict == "working") == (tmux["alex"][1] == "BUSY")   # and they agree

    def test_newest_sample_wins(self, mock_paths):
        from tests.plane_fixtures import ro

        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["IDLE", "BUSY"])
        with ro(mock_paths.root) as conn:
            got = _latest_heartbeats(conn, "test-fleet")
        assert set(got) == {"alice"}
        ts, pane = got["alice"]
        assert pane == "BUSY" and ts.tzinfo is not None and (datetime.now(timezone.utc) - ts).total_seconds() < 120

    def test_case_variant_alias_is_the_same_bot(self, mock_paths):
        from tests.plane_fixtures import ro

        _land_heartbeats(mock_paths.root, "test-fleet", "ALICE", ["BUSY"])
        with ro(mock_paths.root) as conn:
            assert _latest_heartbeats(conn, "test-fleet")["alice"][1] == "BUSY"


# -- Health indicator --------------------------------------------------------


# Disable color for predictable assertions
@pytest.fixture(autouse=True)
def no_color():
    with patch("claudlobby.status._COLOR", False):
        yield


class TestHealthIndicator:
    def test_tmux_down(self):
        bs = BotStatus(name="x", tmux_alive=False, service_active=True)
        assert _health_indicator(bs) == "x"

    def test_service_down(self):
        # service_sub is explicit: the default now means "never asked", which is
        # a different state and renders differently.
        bs = BotStatus(
            name="x", tmux_alive=True, service_active=False, service_sub="dead"
        )
        assert _health_indicator(bs) == "x"

    def test_healthy(self):
        bs = BotStatus(name="x", tmux_alive=True, service_active=True, state="idle")
        assert _health_indicator(bs) == "o"

    def test_blocked(self):
        bs = BotStatus(name="x", tmux_alive=True, service_active=True, state="blocked")
        assert _health_indicator(bs) == "!"

    def test_service_undetermined_is_not_a_failure(self):
        """A supervisor that never answered must not render as a dead one."""
        bs = BotStatus(
            name="x",
            tmux_alive=True,
            service_active=False,
            service_sub=_SVC_UNDETERMINED,
            state="idle",
        )
        assert _health_indicator(bs) == "?"

    def test_tmux_down_outranks_undetermined_service(self):
        """A missing pane still reports x, even when the service did not answer.

        Note this is a scope statement, not a claim that tmux presence is always
        known: _check_tmux_sessions swallows the same timeout. Modelling tmux
        uncertainty is deliberately out of scope for #1044.
        """
        bs = BotStatus(
            name="x",
            tmux_alive=False,
            service_active=False,
            service_sub=_SVC_UNDETERMINED,
        )
        assert _health_indicator(bs) == "x"

    def test_stale_heartbeat(self):
        old = datetime.now(timezone.utc) - timedelta(minutes=15)
        bs = BotStatus(
            name="x",
            tmux_alive=True,
            service_active=True,
            state="idle",
            last_heartbeat=old,
        )
        assert _health_indicator(bs) == "~"


# -- Service rendering (#1044) ------------------------------------------------


def _svc(sub: str, active: bool = False) -> BotStatus:
    return BotStatus(name="x", tmux_alive=True, service_active=active, service_sub=sub)


# The four things the SVC column can mean. Names are what an operator would say.
_SVC_CASES = {
    "up": _svc("running", active=True),
    "not-enrolled": _svc("not-found"),
    "undetermined": _svc(_SVC_UNDETERMINED),
    "down": _svc("dead"),
}


class TestServiceCheckSentinel:
    """The check functions must distinguish a real absence from no answer."""

    @pytest.mark.parametrize(
        "check,args",
        [
            (_check_systemd_service, ("bot", "svc")),
            (_check_launchd_service, ("bot", "svc")),
        ],
        ids=["systemd", "launchd"],
    )
    @pytest.mark.parametrize(
        "exc",
        [subprocess.TimeoutExpired(cmd="x", timeout=5), FileNotFoundError()],
        ids=["timeout", "no-binary"],
    )
    def test_no_answer_is_undetermined(self, check, args, exc):
        with patch("claudlobby.status.subprocess.run", side_effect=exc):
            assert check(*args) == (False, _SVC_UNDETERMINED)

    def test_systemd_nonzero_is_still_not_found(self):
        """A real absence keeps its own answer — this is the existing precedent."""
        with patch("claudlobby.status.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = ""
            assert _check_systemd_service("bot", "svc") == (False, "not-found")

    def test_undetermined_is_not_the_string_systemd_can_report(self):
        """systemd reports a literal SubState of 'unknown' on calls that SUCCEED.

        If the sentinel were that same string, a successful check would render
        as "we could not tell" — the inverse of this bug.
        """
        assert _SVC_UNDETERMINED != "unknown"
        with patch("claudlobby.status.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "ActiveState=failed\nSubState=unknown\n"
            active, sub = _check_systemd_service("bot", "svc")
        assert (active, sub) == (False, "unknown")
        assert _service_display(_svc(sub)) == "down"  # a real answer, rendered red

    def test_never_asked_defaults_to_undetermined(self):
        """collect_fleet_status runs no check on a non-Linux host with no label."""
        assert BotStatus(name="x").service_undetermined is True


class TestServiceDisplayStatesAreDistinct:
    """The point of the fix: undetermined must be unmistakable for up OR down."""

    def test_all_four_states_render_differently(self):
        # Explicit patch: a module-level autouse fixture forces colour OFF, so
        # without this this test would duplicate the no-colour one below.
        with patch("claudlobby.status._COLOR", True):
            rendered = {k: _service_display(bs) for k, bs in _SVC_CASES.items()}
        assert len(set(rendered.values())) == 4, rendered

    def test_all_four_states_render_differently_without_color(self):
        """Colour is not the carrier — a no-colour terminal must still separate them.

        This is the assertion that fails if "undetermined" is rendered as a
        yellow "down": identical glyphs, distinguished only by an SGR code that
        a pipe, a log file or a colour-blind reader never receives.
        """
        rendered = {k: _service_display(bs) for k, bs in _SVC_CASES.items()}
        assert len(set(rendered.values())) == 4, rendered
        assert rendered["undetermined"] == "?"


class TestUndeterminedInAggregates:
    """The summary line, table, detail view and JSON are reports too."""

    def test_summary_names_undetermined_rather_than_implying_down(self):
        statuses = [
            _svc("running", active=True),
            _svc(_SVC_UNDETERMINED),
            _svc(_SVC_UNDETERMINED),
        ]
        out = format_table(statuses, "fleet")
        # The shortfall in "1/3 up" is explained rather than left to read as down.
        assert "1/3 up" in out
        assert "2 undetermined" in out

    def test_summary_omits_the_word_when_nothing_is_undetermined(self):
        statuses = [_svc("running", active=True), _svc("dead")]
        out = format_table(statuses, "fleet")
        assert "undetermined" not in out

    def test_table_row_is_not_the_row_a_dead_unit_gets(self):
        """Sensitive to the rendering, not just to the sentinel's spelling."""
        undet = format_table([_svc(_SVC_UNDETERMINED)], "fleet")
        down = format_table([_svc("dead")], "fleet")
        assert undet != down
        assert "down" in down
        assert "down" not in undet

    def test_detail_view_distinguishes_it_from_down(self):
        undet = format_bot_detail(_svc(_SVC_UNDETERMINED))
        down = format_bot_detail(_svc("dead"))
        assert "down" in down
        assert "down" not in undet
        assert "undetermined" in undet

    def test_json_carries_an_explicit_flag(self):
        """A scripted `if not service_active` must not repeat this bug."""
        doc = json.loads(format_json([_svc(_SVC_UNDETERMINED), _svc("dead")], "fleet"))
        undet, down = doc["bots"]
        assert undet["service_undetermined"] is True
        assert down["service_undetermined"] is False
        # Both are service_active False — the flag is the only discriminator.
        assert undet["service_active"] == down["service_active"] is False


# -- Display helpers ---------------------------------------------------------


class TestStateDisplay:
    def test_idle(self):
        bs = BotStatus(name="x", state="idle")
        assert _state_display(bs) == "idle"

    def test_working(self):
        bs = BotStatus(name="x", state="working")
        assert _state_display(bs) == "working"


class TestTmuxDisplay:
    def test_held(self):
        # #2070: a box holding unsubmitted text is named, not shown as plain "up".
        bs = BotStatus(name="x", tmux_alive=True, pane_state="HELD")
        assert "held" in _tmux_display(bs)

    def test_busy_and_idle_unchanged(self):
        assert "busy" in _tmux_display(BotStatus(name="x", tmux_alive=True, pane_state="BUSY"))
        assert _tmux_display(BotStatus(name="x", tmux_alive=True, pane_state="IDLE")) == "idle"


class TestHeartbeatDisplay:
    def test_no_heartbeat(self):
        bs = BotStatus(name="x")
        assert _heartbeat_display(bs) == "--"

    def test_recent(self):
        bs = BotStatus(
            name="x",
            last_heartbeat=datetime.now(timezone.utc) - timedelta(seconds=30),
        )
        result = _heartbeat_display(bs)
        assert "s ago" in result


# -- Format functions --------------------------------------------------------


class TestFormatTable:
    def test_empty_fleet(self):
        result = format_table([], "test")
        assert "No bots defined" in result

    def test_renders_bot_names(self):
        statuses = [
            BotStatus(name="alice", state="idle", tmux_alive=True, service_active=True),
            BotStatus(
                name="bob", state="working", tmux_alive=True, service_active=True
            ),
        ]
        result = format_table(statuses, "test-fleet")
        assert "alice" in result
        assert "bob" in result
        assert "test-fleet" in result

    def test_summary_line(self):
        statuses = [
            BotStatus(name="a", tmux_alive=True, service_active=True),
            BotStatus(name="b", tmux_alive=False, service_active=True),
        ]
        result = format_table(statuses, "t")
        assert "1/2 up" in result


class TestFormatBotDetail:
    def test_includes_name(self):
        bs = BotStatus(name="alice", state="idle", last_completed="did a thing")
        result = format_bot_detail(bs)
        assert "alice" in result
        assert "did a thing" in result


class TestFormatJson:
    def test_valid_json(self):
        statuses = [
            BotStatus(name="alice", state="idle", tmux_alive=True),
        ]
        result = format_json(statuses, "test")
        parsed = json.loads(result)
        assert parsed["fleet"] == "test"
        assert len(parsed["bots"]) == 1
        assert parsed["bots"][0]["name"] == "alice"
        assert parsed["bots"][0]["state"] == "idle"
        assert parsed["bots"][0]["tmux_alive"] is True

    def test_heartbeat_iso(self):
        ts = datetime(2026, 5, 16, 23, 0, 0, tzinfo=timezone.utc)
        statuses = [BotStatus(name="x", last_heartbeat=ts)]
        result = json.loads(format_json(statuses, "t"))
        assert result["bots"][0]["last_heartbeat"] == "2026-05-16T23:00:00+00:00"


# -- collect_fleet_status (integration-ish, mocked externals) ----------------


class TestCollectFleetStatus:
    def test_basic_collection(self, mock_fleet, mock_paths):
        """Smoke test: collection runs without error and returns all bots."""
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch(
                "claudlobby.status._check_systemd_service",
                return_value=(True, "exited"),
            ),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        assert len(results) == 2
        names = {bs.name for bs in results}
        assert names == {"alice", "bob"}
        # alice has tmux
        alice = next(bs for bs in results if bs.name == "alice")
        assert alice.tmux_alive is True
        # bob does not
        bob = next(bs for bs in results if bs.name == "bob")
        assert bob.tmux_alive is False
        # no plane under this root: the recorded half is UNKNOWN on every bot,
        # said so — never rendered as a healthy blank
        assert alice.plane_unreachable and "plane" in alice.plane_unreachable
        assert _health_indicator(alice) == "?" and _heartbeat_display(alice) == "unknown"
        assert alice.busy_pct_24h is None                      # unknown, not 0%
        assert json.loads(format_json(results, "f"))["bots"][0]["plane_unreachable"]
        table = format_table(results, "test-fleet")
        assert "plane is unreachable" in table and "restore state/plane/plane.db" in table
        assert "plane unreachable" in format_bot_detail(alice)

    def test_one_bot_probes_and_reads_only_that_bot(self, mock_fleet, mock_paths):
        """`bot status B` once probed every bot's tmux/service and read the
        heartbeats twice; now B's probes alone, one heartbeat read, B's row."""
        import subprocess
        import claudlobby.status as status_mod

        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["BUSY"])
        _land_heartbeats(mock_paths.root, "test-fleet", "bob", ["IDLE", "BUSY"])
        reads, probes = [], []
        real_rows, real_run = status_mod._newest_heartbeat_rows, subprocess.run

        def _spy(conn, fleet_name, names=None):
            got = real_rows(conn, fleet_name, names)
            reads.append(set(got))
            return got

        def _run(argv, *a, **kw):              # the native probes, recorded at the process boundary
            if argv and argv[0] in ("tmux", "systemctl", "launchctl"):
                probes.append(argv)
                return subprocess.CompletedProcess(
                    argv, 0, stdout="ActiveState=active\nSubState=running\n", stderr="")
            return real_run(argv, *a, **kw)
        with (
            patch("claudlobby.status.subprocess.run", _run),
            patch("claudlobby.status.platform.system", return_value="Linux"),
            patch("claudlobby.status._newest_heartbeat_rows", _spy),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths, only="bob")
        assert [bs.name for bs in results] == ["bob"]
        assert {p[0] for p in probes} == {"tmux", "systemctl"}, probes
        assert all("bob" in " ".join(p) and "alice" not in " ".join(p) for p in probes), probes
        assert reads == [{"bob"}]                       # ONE read; only bob's row kept
        assert results[0].tmux_alive and results[0].service_active
        assert results[0].pane_state == "BUSY" and results[0].state == "working"
        # the scoped series is exactly the fleet read's bob, matched case-insensitively
        from claudlobby.utilization import fleet_heartbeat_series
        from tests.plane_fixtures import ro
        now = datetime.now(timezone.utc)
        with ro(mock_paths.root) as conn:
            full = fleet_heartbeat_series(conn, "test-fleet", now)
            one = fleet_heartbeat_series(conn, "test-fleet", now, "BOB")
        assert set(full) == {"alice", "bob"} and one == {"bob": full["bob"]}

    def test_the_plane_serves_heartbeat_pane_state_and_utilization(self, mock_fleet, mock_paths):
        """With a plane: alice's newest sample is BUSY (heartbeat + pane state),
        her series rolls up to 100% busy; bob, never recorded, is blank."""
        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["BUSY", "BUSY", "BUSY"])
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        alice = next(bs for bs in results if bs.name == "alice")
        bob = next(bs for bs in results if bs.name == "bob")
        assert not alice.plane_unreachable and alice.pane_state == "BUSY" and alice.last_heartbeat is not None
        assert alice.busy_pct_24h == 100.0 and alice.busy_age_secs is not None
        assert "no actor identity" in alice.work_unavailable
        assert bob.last_heartbeat is None and bob.pane_state == "" and bob.busy_pct_24h == 0.0
        assert "plane is unreachable" not in format_table(results, "test-fleet")

    def test_state_comes_from_the_plane_not_the_file(self, mock_fleet, mock_paths):
        """#1615: STATE and TMUX must answer the SAME question. The file's
        status is the last REPORT's word, frozen until the next report; the
        pane verdict is live. Measured on the estate before this fix: 3 of 4
        rows carried a STATE the pane contradicted, every one of them the
        direction that gets a working bot injected into."""
        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["BUSY", "BUSY"])
        (mock_paths.root / "state" / "fleet-state.json").write_text(
            '{"bots":{"alice":{"status":"idle","current_task":"stale task"}}}')
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        alice = next(bs for bs in results if bs.name == "alice")
        # the file says idle; the pane says BUSY. The pane wins.
        assert alice.state == "working", alice.state
        assert alice.pane_state == "BUSY"
        assert alice.current_task is None

    def test_a_stale_working_in_the_file_does_not_survive_an_idle_pane(self, mock_fleet, mock_paths):
        """The inverse direction, and the one that makes a finished bot look
        busy: `ravi` rendered STATE=working off a report while his pane had
        already gone idle."""
        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["IDLE", "IDLE"])
        (mock_paths.root / "state" / "fleet-state.json").write_text(
            '{"bots":{"alice":{"status":"working","current_task":"stale task"}}}')
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        alice = next(bs for bs in results if bs.name == "alice")
        assert alice.state == "idle", alice.state
        assert alice.current_task is None

    def test_canonical_assignment_block_and_return_are_distinct_from_presence(self, mock_fleet, mock_paths):
        """A queued task is fleet intake; only its current assignment is bot work."""
        from claudlobby.plane.db import connect, db_file
        from claudlobby.plane.identity import resolve_party
        from tests.test_task_state import _insert

        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["BUSY", "BUSY"])
        (mock_paths.root / "state" / "fleet-state.json").write_text(
            '{"bots":{"alice":{"status":"blocked","current_task":"stale task"}}}')
        conn = connect(db_file(mock_paths.root))
        fleet_uid = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet'"
                                 " AND alias='test-fleet'").fetchone()[0]
        # The legacy ingest party resolver did not set parent_uid on actors.
        alice_uid = resolve_party(conn, "bot:test-fleet/alice", now="2026-09-28T00:00:00Z")
        _insert(conn, "work_items", fleet_uid=fleet_uid, work_item_id="wi_canonical",
                title="Canonical work", created_by_uid=alice_uid)
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            queued = next(bs for bs in collect_fleet_status(mock_fleet, mock_paths)
                          if bs.name == "alice")
        assert queued.state == "working" and queued.current_task is None
        assert queued.work_assignments == ()
        assert not queued.work_unavailable

        _insert(conn, "assignments", fleet_uid=fleet_uid, assignment_id="asg_canonical",
                work_item_id="wi_canonical", assignee_uid=alice_uid, assigned_by_uid=alice_uid)
        _insert(conn, "events", fleet_uid=fleet_uid, kind="task", work_item_id="wi_canonical",
                assignment_id="asg_canonical", event="blocked_waiting")
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            busy = next(bs for bs in collect_fleet_status(mock_fleet, mock_paths)
                        if bs.name == "alice")
        assert busy.state == "working" and busy.current_task == "Canonical work"
        assert [(a.task_id, a.assignment_id, a.state, a.instructions_state) for a in busy.work_assignments] == [
            ("wi_canonical", "asg_canonical", "blocked", "none")]

        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["IDLE", "IDLE"])
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            idle = next(bs for bs in collect_fleet_status(mock_fleet, mock_paths)
                        if bs.name == "alice")
        assert idle.state == "blocked" and idle.work_assignments[0].state == "blocked"

        _insert(conn, "events", fleet_uid=fleet_uid, kind="task", work_item_id="wi_canonical",
                assignment_id="asg_canonical", event="returned_blocked")
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            returned = next(bs for bs in collect_fleet_status(mock_fleet, mock_paths)
                            if bs.name == "alice")
        assert returned.state == "idle" and returned.current_task is None
        assert returned.work_assignments == ()

        _insert(conn, "work_items", fleet_uid=fleet_uid, work_item_id="wi_done",
                title="Completed work", created_by_uid=alice_uid)
        _insert(conn, "assignments", fleet_uid=fleet_uid, assignment_id="asg_done",
                work_item_id="wi_done", assignee_uid=alice_uid, assigned_by_uid=alice_uid)
        _insert(conn, "events", fleet_uid=fleet_uid, kind="task", work_item_id="wi_done",
                assignment_id="asg_done", event="completed")
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            done = next(bs for bs in collect_fleet_status(mock_fleet, mock_paths)
                        if bs.name == "alice")
        assert done.current_task is None and done.last_completed == "Completed work"

        _insert(conn, "events", fleet_uid=fleet_uid, kind="task", work_item_id="wi_canonical",
                assignment_id="asg_missing", event="progress")
        conn.close()
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            unresolved = next(bs for bs in collect_fleet_status(mock_fleet, mock_paths)
                              if bs.name == "alice")
        assert any(issue["code"] == "dangling_task_event" for issue in unresolved.work_issues)
        assert unresolved.work_unavailable and unresolved.work_unresolved
        assert "work unresolved" in format_table([unresolved], "test-fleet")

    def test_a_failed_read_of_the_instructions_costs_only_that_field(self, mock_fleet, mock_paths, monkeypatch):
        """#3578: the work itself was read, so it stays; the JSON and the bot's own page say what is unknown and why."""
        import sqlite3

        from claudlobby.plane.db import connect, db_file
        from claudlobby.plane.identity import resolve_party
        from tests.test_task_state import _insert

        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["IDLE", "IDLE"])
        conn = connect(db_file(mock_paths.root))
        fleet_uid = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet'"
                                 " AND alias='test-fleet'").fetchone()[0]
        alice_uid = resolve_party(conn, "bot:test-fleet/alice", now="2026-09-28T00:00:00Z")
        _insert(conn, "work_items", fleet_uid=fleet_uid, work_item_id="wi_canonical",
                title="Canonical work", created_by_uid=alice_uid)
        _insert(conn, "assignments", fleet_uid=fleet_uid, assignment_id="asg_canonical",
                work_item_id="wi_canonical", assignee_uid=alice_uid, assigned_by_uid=alice_uid)
        conn.close()

        copy = mock_paths.root / "state/waiting-messages/test-fleet/alice" / f"0-msg_{'a' * 32}.json"
        copy.parent.mkdir(parents=True)
        copy.write_text("{}")

        def broken(conn, assignments, waiting):
            assert waiting == {copy.stem[2:]}, "what waits on this computer is looked up for it"
            raise sqlite3.OperationalError("no such column")

        monkeypatch.setattr("claudlobby.status.read_instructions", broken)
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        alice = next(bs for bs in results if bs.name == "alice")
        assert alice.current_task == "Canonical work" and not alice.work_unavailable
        assert [(a.assignment_id, a.state, a.instructions_state) for a in alice.work_assignments] == [
            ("asg_canonical", "assigned", None)]
        row = next(bot for bot in json.loads(format_json(results, "test-fleet"))["bots"] if bot["name"] == "alice")
        assert "no such column" in row["instructions_unavailable"]
        assert "  Instructions: unknown (no such column)" in format_bot_detail(alice).splitlines()

    def test_plane_unavailable_never_resurrects_stale_file_work(self, mock_fleet, mock_paths):
        """An unavailable canonical read is unknown even if a stale file exists."""
        state = mock_paths.root / "state"
        state.mkdir()
        (state / "fleet-state.json").write_text(
            '{"bots":{"alice":{"status":"working","current_task":"stale task"}}}')
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value={"alice"}),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        alice = next(bs for bs in results if bs.name == "alice")
        assert alice.plane_unreachable
        assert alice.state == "unknown" and alice.current_task is None
        assert alice.work_unavailable == alice.plane_unreachable
        assert json.loads(format_json(results, "test-fleet"))["bots"][0]["work_unavailable"]

    def test_systemd_check_queries_bot_service_label(self, mock_fleet, mock_paths):
        """#657: on Linux the SVC check must query the BOT_SERVICE unit
        (com.<fleet>.<bot>.service) the installer names the unit after, not
        the bare bot id — otherwise every healthy bot renders SVC=down."""
        from types import SimpleNamespace

        alice_dir = mock_paths.bot_runtime("alice")
        alice_dir.mkdir(parents=True, exist_ok=True)
        (alice_dir / "bot.conf").write_text("BOT_SERVICE=com.test.alice\n")

        queried: list[list[str]] = []

        def fake_run(argv, **kwargs):
            queried.append(argv)
            return SimpleNamespace(
                returncode=0, stdout="ActiveState=active\nSubState=running\n"
            )

        with (
            patch("claudlobby.status.platform.system", return_value="Linux"),
            patch("claudlobby.status._check_tmux_sessions", return_value=set()),
            patch("claudlobby.status.subprocess.run", side_effect=fake_run),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)

        units = [a for argv in queried for a in argv if a.endswith(".service")]
        assert "com.test.alice.service" in units
        assert "alice.service" not in units
        alice = next(bs for bs in results if bs.name == "alice")
        assert alice.service_active is True

    def test_a_manifest_case_variant_cannot_diverge_state_from_tmux(self, mock_paths):
        """The LIVE half of the presence join, pinned through the door that
        builds it (#1615 review, PR #1695 follow-up).

        `TestLatestHeartbeats::test_state_and_tmux_cannot_diverge_on_a_case_
        variant_collision` asserts the same property but hand-builds
        `live = [{"bot": "alex", ...}]` already lower-cased and calls
        `derive_presence` directly — so it never reaches the `_live`
        comprehension in `collect_fleet_status` that does the lowering.
        Reverting that `b.lower()` leaves it green. The claim was covered on
        the recorded half only; this is the live half.

        The mechanism it pins: the live aliases are built from the MANIFEST's
        spelling, while `_presence_rows` lower-cases the recorded ones. Un-
        lowered, a bot declared `Alex` and recorded `alex` mints TWO verdicts,
        and the `{alias.lower(): ...}` collapse keeps whichever `sorted()`
        visited LAST. A mixed-case alias always sorts BEFORE its lower-case
        twin (ASCII 'A' < 'a'), so the record-only verdict wins and the live
        half's own `down` is thrown away — STATE=idle beside TMUX=down, the
        exact divergence #1615 exists to make impossible.
        """
        from claudlobby.config import BotConfig, FleetConfig

        fleet = FleetConfig(
            name="test-fleet",
            manager="Alex",
            service_prefix="com.test",
            bots={"Alex": BotConfig(bot_id="Alex", name="Alex", expertise=["eng"])},
        )
        _land_heartbeats(mock_paths.root, "test-fleet", "alex", ["IDLE", "IDLE"])

        with (
            patch("claudlobby.status._check_tmux_sessions", return_value=set()),
            patch("claudlobby.status._check_systemd_service", return_value=(False, "dead")),
        ):
            alex = next(bs for bs in collect_fleet_status(fleet, mock_paths)
                        if bs.name == "Alex")

        # Preconditions, or the assertion below passes on a plane that never
        # answered: STATE would keep its default and never reach the join.
        assert not alex.plane_unreachable, alex.plane_unreachable
        assert alex.last_heartbeat is not None and alex.pane_state == "IDLE", alex

        assert alex.tmux_alive is False
        assert alex.state == "down", alex.state      # the live half's verdict, kept
        assert (alex.state == "down") == (not alex.tmux_alive)

    def test_a_uniformly_cased_fleet_name_cannot_diverge_state_from_tmux(self, mock_paths):
        """The same line's other half: `plane.fleet`, pinned through the same door.

        Construction by vera on review, who falsified my first attempt at this.
        I built the fleet name MISMATCHED — directory `Test-Fleet`, rows recorded
        under `test-fleet` — watched `plane_session` refuse before `_live` ran,
        and concluded the half was unreachable. Two things were wrong with that.
        The mismatch cannot arise: `composer.py:81,954` exports
        `FLEET_NAME=fleet.name` VERBATIM, so every bot records under whatever
        casing `fleet.yaml` carries and the two sides cannot independently
        disagree. And "unreachable" generalised past what I had shown, which was
        only that ONE construction refuses.

        What does arise: an operator names the overlay directory and `name:`
        consistently in some non-lowercase style. Nothing in `config.py`
        constrains fleet-name casing. Then the plane session SUCCEEDS —
        both sides agree on `Test-Fleet` — and `_presence_rows` lower-cases the
        recorded prefix anyway, so it is the LOWERING ITSELF that must bring the
        live half to meet it. Without it, `bot:Test-Fleet/alex` and
        `bot:test-fleet/alex` are two verdicts and the collapse keeps the
        record-only one: STATE=idle beside TMUX=down.
        """
        from claudlobby.config import BotConfig, FleetConfig
        from tests.package_fixtures import source_package
        from claudlobby.paths import Paths

        fleet_dir = mock_paths.root / "local" / "Test-Fleet"
        (fleet_dir / "runtime" / "bots").mkdir(parents=True, exist_ok=True)
        paths = Paths(root=mock_paths.root, fleet_dir=fleet_dir, package=source_package())
        fleet = FleetConfig(
            name="Test-Fleet",
            manager="alex",
            service_prefix="com.test",
            bots={"alex": BotConfig(bot_id="alex", name="alex", expertise=["eng"])},
        )
        # SAME casing as the fleet name -- what the composer actually produces.
        # The bot id is held lower-case so only `plane.fleet`'s case varies:
        # one conjunct per test, or a single fixture varying both would pass
        # with either lowering removed.
        _land_heartbeats(mock_paths.root, "Test-Fleet", "alex", ["IDLE", "IDLE"])

        with (
            patch("claudlobby.status._check_tmux_sessions", return_value=set()),
            patch("claudlobby.status._check_systemd_service", return_value=(False, "dead")),
        ):
            alex = next(bs for bs in collect_fleet_status(fleet, paths)
                        if bs.name == "alex")

        # Preconditions. The first one is the whole difference from the attempt
        # this replaces: there, the session REFUSED and the join never ran.
        assert not alex.plane_unreachable, alex.plane_unreachable
        assert alex.last_heartbeat is not None and alex.pane_state == "IDLE", alex

        assert alex.tmux_alive is False
        assert alex.state == "down", alex.state
        assert (alex.state == "down") == (not alex.tmux_alive)


class TestRecordedStop:
    """#2243 F8: a bot the stop door stopped reads `stopped`, with who and since, in place of
    `down`. The facts are fleet-pulse's: no installed unit file, and the stop door's record. A
    missing unit with no record is never `stopped`."""

    def _stage(self, tmp_path, mock_paths, monkeypatch, *, record, unit):
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        alice = mock_paths.bot_runtime("alice")
        (alice / "data").mkdir(parents=True, exist_ok=True)
        (alice / "bot.conf").write_text("BOT_SERVICE=com.test.alice\n")
        if unit:
            path = home / ".config/systemd/user/com.test.alice.service"
            path.parent.mkdir(parents=True)
            path.write_text("[Service]\n")
        if record:
            (alice / "data" / ".stopped").write_text(json.dumps({
                "by": "bot:test-fleet/bob", "reason": "parked", "request_id": "r-1",
                "stopped_at": "2026-10-09T20:40:00Z", "stopped_epoch": 1791578400},
                sort_keys=True) + "\n")

    def _alice(self, mock_fleet, mock_paths, sessions=()):
        with (
            patch("claudlobby.status.platform.system", return_value="Linux"),
            patch("claudlobby.status._check_tmux_sessions", return_value=set(sessions)),
            patch("claudlobby.status._check_systemd_service", return_value=(False, "dead")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        rows = json.loads(format_json(results, "test-fleet"))["bots"]
        return next(bs for bs in results if bs.name == "alice"), next(r for r in rows if r["name"] == "alice")

    def test_a_recorded_stop_reads_stopped_with_who_and_since(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        self._stage(tmp_path, mock_paths, monkeypatch, record=True, unit=False)
        alice, row = self._alice(mock_fleet, mock_paths)
        assert alice.state == "stopped"
        assert (row["state"], row["stopped_by"], row["stopped_since"], row["stop_reason"]) == (
            "stopped", "bot:test-fleet/bob", "2026-10-09T20:40:00Z", "parked")
        assert "stopped" in format_table([alice], "test-fleet")

    def test_a_stop_that_waits_is_shown_until_the_bot_is_stopped(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        from claudlobby import stop_request
        self._stage(tmp_path, mock_paths, monkeypatch, record=False, unit=True)
        (mock_paths.root / "state").mkdir(exist_ok=True)
        for label, bot in (("com.test.alice", "alice"), ("com.another.bob", "bob")):
            stop_request.ask(mock_paths.root, label, request_id="1", fleet="f", bot=bot,
                             mode="after_step", by="operator", now_ns=60 * 10**9)
        alice, row = self._alice(mock_fleet, mock_paths, sessions=["alice"])
        assert (row["stopping_since"], row["stopping_by"], row["stopping_now"]) == (
            "1970-01-01T00:01:00Z", "operator", False)
        assert row["stopping_nobody_looks"] is True  # nothing has ever stamped this bot
        (mock_paths.bot_runtime("alice") / "data/.observed").touch()
        # The bot is looked at, and the stop itself has not been tried for ten minutes.
        assert self._alice(mock_fleet, mock_paths, sessions=["alice"])[1]["stopping_nobody_looks"] is True
        stop_request.looked(mock_paths.root, "com.test.alice", request_id="1", waits_for="step")
        assert self._alice(mock_fleet, mock_paths, sessions=["alice"])[1]["stopping_nobody_looks"] is False
        with patch("claudlobby.status._check_tmux_sessions", return_value=set()):
            others = [bs.name for bs in collect_fleet_status(mock_fleet, mock_paths) if bs.stopping]
        assert others == ["alice"]  # never another team's bot of the same name

        stop_request.request_path(mock_paths.root, "com.test.alice").write_text("{")
        alice, row = self._alice(mock_fleet, mock_paths, sessions=["alice"])
        assert (row["stopping"], row["stopping_since"], row["stopping_nobody_looks"]) == ("unreadable", None, None)
        for shown in (format_table([alice], "test-fleet"), format_bot_detail(alice)):
            assert ("a stop is on record here but can't be read; run bot stop alice --cancel to clear it, "
                    "or --now to stop it") in shown

        self._stage(tmp_path, mock_paths, monkeypatch, record=True, unit=False)
        monkeypatch.setenv("HOME", str(tmp_path / "empty"))
        alice, row = self._alice(mock_fleet, mock_paths)
        assert (alice.state, row["stopping_since"]) == ("stopped", None)

    def test_a_damaged_record_is_not_called_a_stop(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        self._stage(tmp_path, mock_paths, monkeypatch, record=True, unit=False)
        (mock_paths.bot_runtime("alice") / "data/.stopped").write_text('{"by": "bot:test-fleet/bob"}')
        alice, row = self._alice(mock_fleet, mock_paths)
        assert (alice.state, row["stopped_by"], row["stopped_since"]) == ("unknown", None, None)

    @pytest.mark.parametrize("installed, record, state", [
        (False, True, "stopped"), (None, True, "unknown"), (True, True, None),
        (False, False, None), (None, False, None)])
    def test_a_record_counts_only_when_the_unit_is_known_to_be_gone(
            self, tmp_path, mock_paths, monkeypatch, installed, record, state):
        from claudlobby.status import _recorded_stop
        self._stage(tmp_path, mock_paths, monkeypatch, record=record, unit=False)
        found, kept = _recorded_stop(mock_paths.bot_runtime("alice"), installed)
        assert found == state and bool(kept) is (state == "stopped")

    @pytest.mark.parametrize("cannot_tell", ["no label", "refused"])
    def test_a_unit_nobody_can_tell_about_is_not_a_missing_one(
            self, tmp_path, mock_fleet, mock_paths, monkeypatch, cannot_tell):
        import claudlobby.status as status
        self._stage(tmp_path, mock_paths, monkeypatch, record=True, unit=False)
        if cannot_tell == "no label":
            (mock_paths.bot_runtime("alice") / "bot.conf").write_text("")
        else:
            def refused(*args, **kwargs):
                raise PermissionError("a synthetic refusal")
            monkeypatch.setattr(status, "unit_installed", refused)
        alice, row = self._alice(mock_fleet, mock_paths)
        assert (alice.state, row["stopped_by"], row["stopped_since"]) == ("unknown", None, None)

    def test_a_missing_unit_with_no_record_is_not_stopped(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        self._stage(tmp_path, mock_paths, monkeypatch, record=False, unit=False)
        alice, row = self._alice(mock_fleet, mock_paths)
        assert alice.state != "stopped" and row["stopped_by"] is None

    def test_a_record_beside_an_installed_unit_is_stale_not_a_stop(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        self._stage(tmp_path, mock_paths, monkeypatch, record=True, unit=True)
        alice, row = self._alice(mock_fleet, mock_paths)
        assert alice.state != "stopped" and row["stopped_by"] is None

    def test_a_refused_claude_sign_in_is_named_while_the_session_is_up(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        self._stage(tmp_path, mock_paths, monkeypatch, record=False, unit=True)
        (mock_paths.bot_runtime("alice") / "data/.signed-out").write_text("1791578400\n")
        alice, row = self._alice(mock_fleet, mock_paths, sessions={"alice"})
        assert (row["state"], row["signed_out_since"]) == ("signed_out", "2026-10-09T20:40:00Z")
        assert "1 signed out of Claude" in format_table([alice], "test-fleet")
        assert "it needs a new sign-in" in format_bot_detail(alice)
        alice, row = self._alice(mock_fleet, mock_paths)  # its session is gone: that comes first
        assert row["signed_out_since"] is None and row["state"] != "signed_out"

    def test_a_window_at_claudes_first_use_screen_is_named_with_what_to_do(self, tmp_path, mock_fleet, mock_paths, monkeypatch):
        from claudlobby import first_use, status
        self._stage(tmp_path, mock_paths, monkeypatch, record=False, unit=True)
        seen = first_use.FirstUse("security-notes", "/a/b c")
        monkeypatch.setattr(first_use, "waiting", lambda _adapter, bot_dir: seen if bot_dir.name == "alice" else None)
        monkeypatch.setattr(status, "_current_service_observations", lambda _fleet, _paths, bots: {
            bot: (True, "running", True) for bot in bots})
        mock_paths = replace(mock_paths, package=replace(
            mock_paths.package, installation=SimpleNamespace(
                native=mock_paths.package.native, data_root=mock_paths.root)))
        do = ("open CLAUDE_CONFIG_DIR='/a/b c' claude once in a terminal on this computer, keep the text style and press "
              "Enter past the security notes; then run claudlobby --fleet test-fleet bot start alice")
        alice, row = self._alice(mock_fleet, mock_paths, sessions={"alice"})
        assert (row["state"], row["first_use"]) == ("first_use", {"screen": "security-notes", "do": do})
        assert "1 at Claude's first-use screens (bot status BOT says what to do)" in format_table([alice], "test-fleet")
        assert ("  Claude:     waits at Claude's first-use screen (the security notes), and does not get past it by "
                "itself:\n"
                f"              {do}\n") in format_bot_detail(alice)
        alice, row = self._alice(mock_fleet, mock_paths)  # its window is gone
        assert row["first_use"] is None and row["state"] != "first_use"


# -- each bot's live context (#2206) -------------------------------------------


class TestContextInStatus:
    """Each bot's live context rides fleet status from the transcript reader
    `fleet usage` uses: null with the reader's reason when the transcript
    cannot answer, never 0."""

    def _transcript(self, mock_paths, bot, rows):
        from claudlobby.isolation import transcript_slug
        from tests.conftest import write_jsonl

        directory = Path.home() / ".claude" / "projects" / transcript_slug(
            mock_paths.bot_runtime(bot))
        directory.mkdir(parents=True)
        write_jsonl(directory / "s1.jsonl", rows)

    def test_each_bots_context_rides_fleet_status(self, mock_fleet, mock_paths):
        self._transcript(mock_paths, "alice", [{
            "type": "assistant", "isSidechain": False, "sessionId": "s1",
            "timestamp": "2026-10-06T20:31:02Z",
            "message": {"role": "assistant", "model": "m", "content": [],
                        "usage": {"input_tokens": 7, "cache_creation_input_tokens": 300,
                                  "cache_read_input_tokens": 503079, "output_tokens": 9}}}])
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value=set()),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        alice = next(bs for bs in results if bs.name == "alice")
        bob = next(bs for bs in results if bs.name == "bob")
        assert alice.context["tokens"] == 503386          # 7 + 300 + 503079
        assert bob.context["tokens"] is None              # no transcript: unknown, not 0
        assert bob.context["reason"] == "transcript_directory_missing_or_untrusted"
        rows = {row["name"]: row for row in json.loads(format_json(results, "f"))["bots"]}
        assert rows["alice"]["context"]["tokens"] == 503386
        assert rows["alice"]["context"]["at"] == "2026-10-06T20:31:02+00:00"
        assert rows["bob"]["context"]["tokens"] is None
        table = format_table(results, "test-fleet")
        assert "CONTEXT" in table and "503k" in table
        assert "Context:    503,386 tokens" in format_bot_detail(alice)
        assert ("Context:    unknown (transcript_directory_missing_or_untrusted)"
                in format_bot_detail(bob))

    @staticmethod
    def _row(model=None):
        message = {"role": "assistant", "content": [],
                   "usage": {"input_tokens": 7, "cache_creation_input_tokens": 300,
                             "cache_read_input_tokens": 503079, "output_tokens": 9}}
        if model is not None:
            message["model"] = model
        return {"type": "assistant", "isSidechain": False, "sessionId": "s1",
                "timestamp": "2026-10-06T20:31:02Z", "message": message}

    @staticmethod
    def _collect(mock_fleet, mock_paths):
        with (
            patch("claudlobby.status._check_tmux_sessions", return_value=set()),
            patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
        ):
            results = collect_fleet_status(mock_fleet, mock_paths)
        return {bs.name: bs for bs in results}, results

    def test_the_model_rides_beside_the_tokens(self, mock_fleet, mock_paths):
        """#2979: the model of the call `context` counts rides in the JSON row
        and in the bot's detail; null beside null tokens, under their reason."""
        self._transcript(mock_paths, "alice", [self._row("claude-opus-4-8")])
        bots, results = self._collect(mock_fleet, mock_paths)
        rows = {row["name"]: row for row in json.loads(format_json(results, "f"))["bots"]}
        assert rows["alice"]["context"]["model"] == "claude-opus-4-8"
        bob = rows["bob"]["context"]
        assert (bob["tokens"], bob["model"], bob["reason"]) == (
            None, None, "transcript_directory_missing_or_untrusted")
        assert ("Context:    503,386 tokens at 2026-10-06T20:31:02+00:00 (the newest main-chain "
                "call, model claude-opus-4-8)") in format_bot_detail(bots["alice"])
        assert ("Context:    unknown (transcript_directory_missing_or_untrusted)"
                in format_bot_detail(bots["bob"]))

    def test_a_row_naming_no_model_reads_unknown_in_the_detail(self, mock_fleet, mock_paths):
        self._transcript(mock_paths, "alice", [self._row()])
        bots, _ = self._collect(mock_fleet, mock_paths)
        alice = bots["alice"]
        assert (alice.context["tokens"], alice.context["model"]) == (503386, None)
        assert "(the newest main-chain call, model unknown)" in format_bot_detail(alice)

    def test_a_reader_fault_costs_the_model_with_the_tokens(self, mock_fleet, mock_paths):
        """A fault in the reader costs `context`, never the status read: the
        model is null beside the tokens, under the fault's reason."""
        self._transcript(mock_paths, "alice", [self._row("claude-opus-4-8")])
        with patch("claudlobby.transcript_usage.current_context",
                   side_effect=RuntimeError("reader fault")):
            bots, _ = self._collect(mock_fleet, mock_paths)
        context = bots["alice"].context
        assert (context["tokens"], context["model"], context["reason"]) == (
            None, None, "context_read_failed: RuntimeError")

    def _land_first_call(self, mock_paths, row, boundary, session):
        """A plane holding alice's heartbeat (so the plane answers for the
        fleet) and one first-call event for `session`; every outcome committed."""
        from claudlobby.compactions import first_call_event
        from claudlobby.plane.emit_api import emit_batch
        from claudlobby.transcript_usage import main_call

        _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["IDLE"])
        event = first_call_event("test-fleet", "alice", boundary, main_call(row), session,
                                 datetime.now(timezone.utc).isoformat())
        out = emit_batch(mock_paths.root, [event])
        assert all(o.status == "committed" for o in out), out

    def _recent(self, mock_paths):
        """A call row a few minutes old, and a boundary just before it."""
        now = datetime.now(timezone.utc)
        row = self._row("m")
        row["timestamp"] = (now - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._transcript(mock_paths, "alice", [row])
        boundary = {"at": (now - timedelta(minutes=4)).isoformat(), "trigger": "manual",
                    "pre_tokens": 600000, "post_tokens": 17666, "session": "s1", "uuid": "u1"}
        return row, boundary

    def test_a_recorded_first_call_rides_the_context_of_its_session(self, mock_fleet, mock_paths):
        row, boundary = self._recent(mock_paths)
        self._land_first_call(mock_paths, row, boundary, "s1")
        bots, results = self._collect(mock_fleet, mock_paths)
        first = bots["alice"].context["compaction_first_call"]
        assert (first["tokens"], first["pre_tokens"], first["post_tokens"]) == (
            503386, 600000, 17666)
        assert first["compacted_at"] == boundary["at"]
        assert bots["bob"].context["compaction_first_call"] is None
        # No compact_boundary row sits in alice's transcript, so the detail shows the first call.
        assert "its first call 503,386 tokens" in format_bot_detail(bots["alice"])
        rows = {r["name"]: r for r in json.loads(format_json(results, "f"))["bots"]}
        assert rows["alice"]["context"]["compaction_first_call"]["tokens"] == 503386

    def test_a_first_call_of_another_session_is_not_shown(self, mock_fleet, mock_paths):
        row, boundary = self._recent(mock_paths)
        self._land_first_call(mock_paths, row, {**boundary, "session": "s0"}, "s0")
        bots, _ = self._collect(mock_fleet, mock_paths)
        assert bots["alice"].context["compaction_first_call"] is None


# -- the first call after a compaction (#2206) --------------------------------


def _first_call_row(bot, ts, session="s1", tokens=40000):
    return {"ts": ts, "ts_local": ts.replace("Z", "+00:00"), "bot": bot,
            "type": "compaction_first_call", "source": "compactions",
            "data": {"tokens": tokens, "model": "m", "compacted_at": "2026-10-06T20:33:29+00:00",
                     "trigger": "manual", "pre_tokens": 500000, "post_tokens": 17666,
                     "boundary": "u1", "session": session}}


class TestFirstCallInContext:
    def test_the_newest_row_per_bot_wins_whatever_the_bot_case(self):
        from claudlobby.status import _newest_first_calls

        rows = [_first_call_row("Alice", "2026-10-06T21:00:00Z", tokens=2),
                _first_call_row("alice", "2026-10-06T20:00:00Z", tokens=1),
                _first_call_row("bob", "2026-10-06T19:00:00Z", tokens=3)]
        newest = _newest_first_calls(rows)
        assert newest["alice"]["data"]["tokens"] == 2
        assert newest["bob"]["data"]["tokens"] == 3

    def test_a_row_is_kept_only_for_the_session_context_reads(self):
        from claudlobby.status import _first_call_of

        row = _first_call_row("alice", "2026-10-06T21:00:00Z", session="s1")
        kept = _first_call_of(row, "s1")
        assert kept["tokens"] == 40000 and kept["at"] == "2026-10-06T21:00:00+00:00"
        assert kept["compacted_at"] == "2026-10-06T20:33:29+00:00"
        assert _first_call_of(row, "s2") is None
        assert _first_call_of(None, "s1") is None

    def test_the_detail_labels_postTokens_and_shows_the_first_call(self):
        from claudlobby.status import _context_detail

        base = {"tokens": 50000, "at": "2026-10-06T22:00:00+00:00", "model": "m"}
        after = {"at": "2026-10-06T21:30:00+00:00", "pre_tokens": 500000, "post_tokens": 17666}
        compacted = _context_detail({**base, "compacted_after": after})
        assert ("; compacted after it at 2026-10-06T21:30:00+00:00, 500,000 -> 17,666 "
                "(Claude Code's postTokens)") in compacted
        first = _first_call_of_row()
        shown = _context_detail({**base, "compacted_after": None, "compaction_first_call": first})
        assert ("; last compacted at 2026-10-06T20:33:29+00:00, 500,000 -> 17,666 "
                "(Claude Code's postTokens); its first call 40,000 tokens at "
                "2026-10-06T21:00:00+00:00") in shown
        assert "first call" not in _context_detail(
            {**base, "compacted_after": None, "compaction_first_call": None})
        # While a compaction is the newest thing, the first call is not shown.
        assert "its first call" not in _context_detail(
            {**base, "compacted_after": after, "compaction_first_call": first})


def _first_call_of_row():
    from claudlobby.status import _first_call_of

    return _first_call_of(_first_call_row("alice", "2026-10-06T21:00:00Z"), "s1")
