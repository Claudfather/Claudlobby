"""fleet-pulse's failed-units leg (#2532): an owned unit in the failed state is
reported once an episode, a passing one is not, and a host unit is recorded once
a host and paged nowhere.

Each case drives the REAL sweep through the browser leg's harness (the repo's
claudlobby/_runtime_scripts/ linked file by file; plane-emit.sh and tg-post.sh
append what they are given to files). A stand-in CLI answers the sweep's
`host supervision failed` read with the test's own result, so the rows here are
the read's output, not native state: tests/test_failed_units.py covers the read,
and tests/test_supervisor_adapter.sh the native calls under it. The launchd rows
are a test double; no native manager is read.
"""

from __future__ import annotations

import json
from pathlib import Path
import platform
import shlex
import shutil
import subprocess

import pytest

from tests.test_fleet_pulse_browsers import APP, Host, _browser, _left_by
from tests.conftest import constructed_env

# These are normalized read rows, independent of the native manager/browser leg.
pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="fleet-pulse needs tmux")

SYSTEMD = "ActiveState=failed SubState=failed Result=exit-code ExecMainStatus=4"


class UnitsHost(Host):
    """The browser leg's host with fleet F, its escalation chat, and a CLI that answers the read."""

    def __init__(self, tmp):
        super().__init__(tmp)
        self.cli = tmp / "claudlobby"
        self.fleet("F", "com.t", ["b1", "b2"])
        self.reads([])
        # Observe only the read this scene replaces; all other CLI doors stay real.
        common = self.lib / "lib-common.sh"
        source = common.read_text()
        common.unlink()
        common.write_text(source + '\nclaudlobby_cli() {\n  case "$*" in\n'
            '    *"host supervision failed") ' + shlex.quote(str(self.cli)) + ' "$@" ;;\n'
            '    *) "$CLAUDLOBBY_CLI" "$@" ;;\n  esac\n}\n')
        self.native_calls = tmp / "systemctl.calls"
        (self.bin / "systemctl").write_text('#!/bin/sh\nprintf "%s\n" "$*" >> '
                                           + shlex.quote(str(self.native_calls)) + '\nexit 3\n')

    def reads(self, units, *, refused=None):
        body = ({"ok": False, "error": {"code": "unavailable", "message": refused}} if refused
                else {"ok": True, "data": {"units": units}})
        self.cli.write_text("#!/bin/bash\ncase \" $* \" in\n    *\" host supervision failed \"*)\n"
                            f"        cat <<'JSON'\n{json.dumps(body)}\nJSON\n        exit {6 if refused else 0} ;;\n"
                            "esac\nexit 0\n")
        self.cli.chmod(0o755)

    def sweep(self, fleet):
        return super().sweep(fleet, FLEET_PULSE_ESCALATION_CHAT_ID="-1001234567890",
                             FLEET_PULSE_ESCALATION_STATE_DIR=str(self.tmp / "sender"))

    def close(self):
        super().close()
        if platform.system() != "Linux":
            assert not self.native_calls.exists(), "normalized-row tests invoked systemctl"

    def recorded(self, kind="unit_failed"):
        rows = []
        for line in self.capture.read_text().splitlines() if self.capture.exists() else []:
            for event in json.loads(line)["events"]:
                if event["payload"]["event"] == kind:
                    rows.append((event["fleet"], event["payload"]["data"]["data"]))
        return rows

    def pages(self):
        return self.tg.read_text().splitlines() if self.tg.exists() else []

    def keys(self, name):
        path = self.root / "state" / "pulse" / name
        return path.read_text().split() if path.exists() else []


@pytest.fixture
def host(tmp_path):
    h = UnitsHost(tmp_path)
    try:
        yield h
    finally:
        h.close()


def unit(name, *, scope="fleet", fleet="F", bot=None, surface="systemd", state="failed", detail=SYSTEMD,
         template=None):
    return {"unit": name, "scope": scope, "fleet": None if scope == "host" else fleet, "bot": bot,
            "surface": surface, "state": state, "detail": detail, "template": template}


def page(name, fleet="F"):
    return f"FLEET ALERT ({fleet}): {name} failed (systemd {SYSTEMD}). Its log: journalctl --user -u {name}"


def test_a_unit_forced_to_fail_is_recorded_and_paged_once(host):
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    host.sweep("F")
    assert host.recorded() == [("F", {"unit": "com.t.creds-check.service", "scope": "fleet",
                                      "surface": "systemd", "detail": SYSTEMD, "template": None})]
    assert host.pages() == [page("com.t.creds-check.service")]
    assert host.keys("F.units_failed") == host.keys("F.units_failed.paged") == ["com.t.creds-check.service"]
    assert f"Failed units: com.t.creds-check.service (fleet, systemd {SYSTEMD});" in host.summary("F")


def test_a_passing_unit_a_bot_unit_and_another_fleets_unit_are_not_reported(host):
    host.fleet("G", "com.u", ["g1", "g2"])
    # the read lists only failed and running units: a passing one is in neither
    host.reads([unit("com.t.b1.service", scope="bot", bot="b1"), unit("com.u.creds-check.service", fleet="G")])
    host.sweep("F")
    assert host.recorded() == [] and host.pages() == [] and host.keys("F.units_failed") == []
    assert "Failed units" not in host.summary("F")
    host.sweep("G")
    assert [data["unit"] for _, data in host.recorded()] == ["com.u.creds-check.service"]
    assert host.pages() == [page("com.u.creds-check.service", fleet="G")]


def test_a_failure_that_clears_and_recurs_is_a_new_episode(host):
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    host.reads([])
    host.sweep("F")
    assert host.keys("F.units_failed") == host.keys("F.units_failed.paged") == []
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    assert len(host.recorded()) == 2
    assert host.pages() == [page("com.t.creds-check.service")] * 2


def test_a_run_in_progress_holds_an_open_episode_and_opens_none(host):
    running = unit("com.t.creds-check.service", state="running", detail="ActiveState=activating")
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    host.reads([running])
    host.sweep("F")
    assert host.keys("F.units_failed") == ["com.t.creds-check.service"]
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    assert len(host.recorded()) == 1 and len(host.pages()) == 1
    host.reads([])
    host.sweep("F")
    host.reads([running])
    host.sweep("F")
    assert host.keys("F.units_failed") == [] and len(host.recorded()) == 1 and len(host.pages()) == 1


def test_a_host_unit_is_recorded_once_a_host_on_its_own_anchor_and_paged_nowhere(host):
    host.fleet("G", "com.u", ["g1", "g2"])
    host.pending()
    host.reads([unit("claudlobby-disk-monitor.service", scope="host")])
    for fleet in ("G", "F", "G", "F"):
        host.sweep(fleet)
    assert host.recorded() == [("_host", {"unit": "claudlobby-disk-monitor.service", "scope": "host",
                                          "surface": "systemd", "detail": SYSTEMD, "template": None})]
    assert host.pages() == []
    assert host.keys("_host.units_failed") == ["claudlobby-disk-monitor.service"]
    assert host.keys("F.units_failed") == host.keys("G.units_failed") == []
    assert "Failed units: claudlobby-disk-monitor.service (host," in host.summary("F")
    assert "Failed units" not in host.summary("G")
    host.reads([])
    host.sweep("G")
    assert host.keys("_host.units_failed") == ["claudlobby-disk-monitor.service"]
    host.sweep("F")
    assert host.keys("_host.units_failed") == []


def test_a_page_that_did_not_go_out_is_tried_again_with_no_second_record(host):
    (host.lib / "tg-post.sh").write_text(
        '#!/bin/bash\n[ ! -e "$TG_CAPTURE.fail" ] || exit 3\nprintf "%s\\n" "$1" >> "$TG_CAPTURE"\n')
    (host.tmp / "tg.log.fail").write_text("")
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    assert len(host.recorded()) == 1 and host.pages() == []
    assert host.keys("F.units_failed") == ["com.t.creds-check.service"]
    assert host.keys("F.units_failed.paged") == []
    assert [data["for_event"] for _, data in host.recorded("alert_delivery_failed")] == ["unit_failed"]
    (host.tmp / "tg.log.fail").unlink()
    host.sweep("F")
    host.sweep("F")
    assert len(host.recorded()) == 1
    assert host.pages() == [page("com.t.creds-check.service")]
    assert host.keys("F.units_failed.paged") == ["com.t.creds-check.service"]


def test_a_refused_read_touches_no_key_and_a_bound_sweep_pages_its_guard_once(host):
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    host.reads([], refused="failed units cannot be read: no user manager")
    result = host.sweep("F")
    host.sweep("F")
    assert "failed-units read refused (rc=6): failed units cannot be read: no user manager" in result.stderr
    assert host.keys("F.units_failed") == ["com.t.creds-check.service"]
    assert host.pages() == [page("com.t.creds-check.service"),
                            "FLEET ALERT: the failed-units read for F is refused - a failed job unit cannot "
                            "be seen until it reads again. (failed units cannot be read: no user manager)"]
    host.reads([unit("com.t.creds-check.service")])
    host.sweep("F")
    assert len(host.recorded()) == 1 and len(host.pages()) == 2


def test_a_failure_template_instance_and_a_launchd_job_say_what_failed(host):
    host.reads([unit("com.t.job-failed@com.t.sweep.service.service", template="com.t.job-failed@.service"),
                unit("com.t.notify", surface="launchd", detail="last exit status 1")])
    host.sweep("F")
    assert host.pages() == [
        "FLEET ALERT (F): com.t.job-failed@com.t.sweep.service.service failed (systemd " + SYSTEMD
        + "). Alert delivery is unconfirmed. Check the log before retrying. "
        "Its log: journalctl --user -u com.t.job-failed@com.t.sweep.service.service",
        "FLEET ALERT (F): com.t.notify failed (launchd last exit status 1)."]
    assert [data["template"] for _, data in host.recorded()] == ["com.t.job-failed@.service", None]


def test_an_unbound_sweep_refuses_before_any_read_or_effect(host):
    host.reads([unit("com.t.creds-check.service")])
    result = subprocess.run(["bash", str(host.lib / "fleet-pulse.sh"), "F"],
        env=constructed_env(HOME=host.root / "home", CLAUDLOBBY_ROOT=host.root),
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 3
    assert "use claudlobby fleet pulse for the current runtime" in result.stderr
    assert host.recorded() == [] and host.pages() == [] and host.keys("F.units_failed") == []


@pytest.mark.parametrize("refused", [None, "--escalation", "--escalated", "missing_conf", "all_stopped", "unknown_stop", "service_read",
                                       "route", "window", "no_route", "pane", "blank", "socket", "session", "peer", "--all"])
def test_pulse_completion_requires_managed_members_and_readers(host, refused):
    """A dark reader still pages and exits cleanly, but cannot verify work."""
    directory, suffix = (("Library/LaunchAgents", "plist") if platform.system() == "Darwin"
                         else (".config/systemd/user", "service"))
    units = host.root / "home" / directory
    units.mkdir(parents=True, exist_ok=True)
    for bot in ("b1", "b2"):
        (units / f"com.t.{bot}.{suffix}").touch()
        conf = host.root / f"local/F/runtime/bots/{bot}/bot.conf"
        other = refused == "peer" and bot == "b1"
        conf.write_text(conf.read_text().replace(f"t2332-none-{bot}", "peer.b1" if other else f"com.t.{bot}"))
    members = [f"{bot}:com.t.{bot}:{host.tmux}" for bot in ("b1", "b2")]
    observed = host.tmp / "observed"
    with (host.lib / "lib-common.sh").open("a") as common:
        common.write(f'\nexec 9>>{shlex.quote(str(observed))}\nCLAUDLOBBY_JOB_FD=9\n')
        # The global failed-unit read still succeeds if one live lookup fails.
        failure = "com.t.b1" if refused == "service_read" else ""
        common.write(f'service_is_active() {{ [ "$1" != "{failure}" ]; }}\n')
        if refused == "socket":
            common.write("tmux_socket_for_bot() { return 1; }\n")
        # Model an observable live session, except for declared stops or a refused query.
        if refused not in ("all_stopped", "unknown_stop", "peer"):
            common.write(f"check_tmux_session() {{ return {1 if refused == 'session' else 0}; }}\n")
            common.write(f"pane_capture() {{ return {1 if refused == 'pane' else 0}; }}\n")
            if refused == "blank":
                # A bare name also selects a different session with that prefix.
                common.write('pane_capture() { [ "$2" = "=b1:" ] || [ "$2" = "=b2:" ]; }\n')
        elif refused == "unknown_stop":
            common.write('check_tmux_session() { [ "$1" = b2 ]; }\npane_capture() { return 0; }\n')
    if refused == "peer":
        # Both exact b1 sessions answer. Only the published socket can prove work.
        sockets = ("com.t.b1", "peer.b1")
        try:
            for sock in sockets:
                assert host.tmux_cmd("-L", sock, "new-session", "-d", "-s", "b1", "sleep 300").returncode == 0
            host.sweep("F")
            assert observed.read_text().splitlines() == ["done"]
        finally:
            for sock in sockets:
                host.tmux_cmd("-L", sock, "kill-server")
        return
    if refused == "--all":
        # The one read of the work past its deadline. Without it the members' lines are withheld too.
        (host.lib / "dispatch-overdue.py").write_text(
            "import sys\nprint('the plane is UNREACHABLE (stub)', file=sys.stderr)\n"
            "sys.exit(3 if '--all' in sys.argv else 0)\n")
        host.sweep("F")
        assert observed.read_text() == ""
        return
    if refused in ("pane", "blank", "socket", "session"):
        host.sweep("F")
        assert observed.read_text().splitlines() == ([*members, "done"] if refused == "blank" else ["done"])
        return
    if refused in ("route", "window", "no_route"):
        configured = refused != "no_route"
        if refused == "window":
            clock = host.bin / "date"
            clock.write_text('#!/bin/sh\ncase "$*" in *"17 minutes"*|*"-v-17M"*) exit 1 ;; esac\nexec /bin/date "$@"\n')
            clock.chmod(0o755)
        result = Host.sweep(host, "F", FLEET_PULSE_ESCALATION_WINDOW="17",
                            FLEET_PULSE_ESCALATION_CHAT_ID="-1001234567890" if configured else "",
                            FLEET_PULSE_ESCALATION_STATE_DIR=str(host.tmp / "sender") if refused == "window" else "")
        if refused == "route":
            assert "target REFUSED" in result.stderr
        assert ("done" in observed.read_text().splitlines()) == (not configured)
        return
    if refused == "all_stopped":
        for bot in ("b1", "b2"):
            (units / f"com.t.{bot}.{suffix}").unlink()
            (host.root / f"local/F/runtime/bots/{bot}/data/.stopped").write_text(
                '{"stopped_epoch": 1700000000, "by": "operator"}\n')
        Host.sweep(host, "F", FLEET_PULSE_ESCALATION_CHAT_ID="")
        # No escalation chat and no active bots. Neither event window was read.
        assert observed.read_text().splitlines() == ["b1:com.t.b1:stopped", "b2:com.t.b2:stopped"]
        return
    if refused == "unknown_stop":
        (units / f"com.t.b1.{suffix}").unlink()
        (host.root / "local/F/runtime/bots/b1/data/.stopped").write_text("invalid")
        host.sweep("F")
        # Pulse keeps its tolerant alert policy. The reader must prove the exemption.
        assert observed.read_text().splitlines() == ["b1:com.t.b1:stopped", members[1], "done"]
        return
    if refused == "missing_conf":
        host.prepare()
        (host.root / "local/F/runtime/bots/b1/bot.conf").unlink()
        refused_run = host.launch("F")
        assert refused_run.returncode != 0 and "roster" in refused_run.stderr
        assert not observed.exists()
        return
    elif refused in ("--escalation", "--escalated"):
        (host.lib / "plane-lookup.py").write_text(
            f"import sys\nsys.exit(3 if {refused!r} in sys.argv else 0)\n")
    result = host.sweep("F")
    lines = observed.read_text().splitlines()
    if refused == "service_read":
        assert host.recorded("service_down")
        assert lines == [members[1], "done"], result.stderr[-1000:]
        if platform.system() == "Linux":
            # The same incident with a positive state is a completed check.
            (host.bin / "systemctl").write_text(
                '#!/bin/sh\ncase "$*" in *"show -p ActiveState --value com.t.b1") echo failed ;; *) exit 3 ;; esac\n')
            observed.write_text("")
            host.sweep("F")
            assert observed.read_text().splitlines() == [*members, "done"]
        return
    assert lines == members + ([] if refused else ["done"]), result.stderr[-1000:]
    if refused:
        assert "UNREACHABLE" in result.stderr
        assert any("UNREACHABLE" in page for page in host.pages())


def _publish_pulses(host, *teams):
    """Give the observation fixture real committed pulse commands without installing services."""
    from claudlobby import active_config, composer, config_staging, config_units
    from claudlobby.standalone.installation import read_installation

    installation = read_installation(Path(host.published).parent.parent)
    snapshot, contexts = active_config.read_current_snapshot(host.root, installation=installation)
    for team in teams:
        fleet, paths = contexts[team].fleet, contexts[team].paths
        for name, bot in fleet.bots.items():
            stem = f"{fleet.service_prefix}.{name}"
            files = {stem + ".plist": (composer.compose_launchd_plist(bot, fleet, paths).encode(), 0o644),
                     stem + ".service": (composer.compose_systemd_unit(bot, fleet, paths).encode(), 0o644)}
            snapshot["units"].extend(config_units.unit_family(files, destination=paths.bot_runtime(name),
                scope="bot", phase="bots", fleet=team, bot=name))
        timers = composer.compose_fleet_timers(fleet, paths, {"jobs": {"fleet-pulse": {}}}, cascade={})
        snapshot["units"].extend(config_units.job_units(config_staging._snapshot(timers), destination=timers,
                                                       scope="fleet", fleet=team))
    for row in snapshot["units"]:
        snapshot["owned_outputs"].append({"target": row["source"], "state": {
            "kind": "file", "mode": row["mode"], "sha256": row["sha256"]}})
    previous = snapshot["fingerprint"]
    snapshot["fingerprint"] = active_config._fingerprint(snapshot)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=previous)


def test_browser_owner_and_host_reporter_follow_the_publication(host):
    host.fleet("B", "com.idle", ["idle"])  # Published but without a scheduled pulse.
    host.fleet("G", "com.u", ["g1", "b2"], manager=("com.u.b2", "b2"))
    # Both fleets have a b2. A fallback socket must stay in the owning team.
    for fleet, label in (("F", "com.t"), ("G", "com.u")):
        for conf in (host.root / f"local/{fleet}/runtime/bots").glob("*/bot.conf"):
            text = conf.read_text().split("MANAGER_TMUX=")[0]
            conf.write_text(text.replace("t2332-none-", label + ".") + "MANAGER_TMUX=b2\n")
    pushed = host.tmp / "pushes"
    with (host.lib / "lib-common.sh").open("a") as script:
        script.write(f'\ncheck_tmux_session() {{ [ "$1" = b2 ]; }}\n'
                     'pane_capture() { echo "> "; }\nbot_tmux() { :; }\n'
                     'bot_tmux_send() { printf "%s\\n" "$*" >> ' + shlex.quote(str(pushed)) + '; }\n')
    host.pending()
    _publish_pulses(host, "F", "G")
    host.reads([unit("claudlobby-disk-monitor.service", scope="host")])
    _browser(host, 1000, _left_by(host, "com.u.g1.service"), f"{APP}/app-org.chromium.Chromium-1000.scope")
    _browser(host, 2000, 1, "/user.slice/user-1000.slice/session-2.scope")
    _browser(host, 3000, _left_by(host, "com.idle.idle.service", 950), f"{APP}/app-org.chromium.Chromium-3000.scope")
    for team in ("F", "G"):
        host.sweep(team)
    assert [team for team, _ in host.recorded()] == ["_host"]
    assert "claudlobby-disk-monitor.service" in host.summary("F")
    assert "claudlobby-disk-monitor.service" not in host.summary("G")
    assert sorted((f, data["pid"], data["owner"]) for f, _, data in host.reports()) == [
        ("F", 2000, None), ("G", 1000, "g1")]
    sends = [s for s in pushed.read_text().splitlines() if "browser_outside_render" in s]
    assert len(sends) == 2
    assert "com.t.b2" in sends[0] and "2000" in sends[0]
    assert "com.u.b2" in sends[1] and "1000" in sends[1]
    assert "stale" not in pushed.read_text()


@pytest.mark.parametrize("change", ["duplicate", "moved", "during"])
def test_uncertain_publication_never_retires_seen_keys_or_credits_a_sweep(host, change):
    host.fleet("G", "com.u", ["g1"])
    other = host.root / "local/G/runtime/bots/g1/bot.conf"
    if change == "duplicate":
        other.write_text(other.read_text().replace("com.u.g1", "com.t.b1"))
    observed = host.tmp / "observed"
    with (host.lib / "lib-common.sh").open("a") as script:
        script.write(f'\nexec 9>>{shlex.quote(str(observed))}\nCLAUDLOBBY_JOB_FD=9\n')
    if change == "during":
        (host.lib / "browser-scan.py").unlink()
        (host.lib / "browser-scan.py").write_text(
            'import os, pathlib\n(pathlib.Path(os.environ["CLAUDLOBBY_ROOT"])/"state/config.json").write_text("{}")\n')
    host.prepare()
    if change == "moved":
        other.write_text(other.read_text().replace("com.u.g1", "com.t.b1"))
    keys = [host.root / "state/pulse" / name for name in ("F.browsers", "_host.units_failed")]
    for key in keys:
        key.write_text("kept\n")
    result = host.launch("F")
    assert result.returncode != 0
    assert "roster" in result.stderr or "private fleet pulse failed" in result.stderr
    assert all(key.read_text() == "kept\n" for key in keys)
    assert not host.reports() and not host.recorded() and not host.pages()
    if change == "during":
        assert "done" not in observed.read_text().splitlines()
    else:
        assert not observed.exists()
