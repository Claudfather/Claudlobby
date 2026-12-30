"""Offline briefing-timer checks. Only the live rehearsal observes activation
by user systemd. The event tests use synthetic records on a private Plane."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from uuid import uuid4

from claudlobby.composer import compose_fleet_timers
from claudlobby.config import load_fleet
from claudlobby.paths import Paths
from tests.conftest import constructed_env
from tests.package_fixtures import git_package
from tests.plane_setup import initialize_plane

REPO = Path(__file__).resolve().parent.parent
REHEARSAL = REPO / "harness" / "rehearse-briefing-timer.sh"


def test_recompose_prunes_the_last_briefing_slot_on_both_platforms(tmp_path):
    root = tmp_path / "root"
    overlay = root / "local" / "briefing-rehearsal"
    overlay.mkdir(parents=True)
    paths = Paths(root=root, fleet_dir=overlay, package=git_package(root))
    manifest = """\
fleet:
  name: briefing-rehearsal
  manager: rbot
  service_prefix: com.rehearsal
  system_defaults: false
  bots:
    rbot:
      expertise: [software-engineering]
"""

    def recompose(text: str) -> Path:
        paths.fleet_yaml.write_text(text)
        fleet, defaults = load_fleet(paths.fleet_yaml)
        return compose_fleet_timers(fleet, paths, defaults)

    timers = recompose(manifest + '      briefing: {slots: {morning: "*-*-* 08:30:00"}}\n')
    extensions = ("service", "timer", "plist")
    for ext in extensions:
        assert (timers / f"com.rehearsal.briefing-rbot-morning.{ext}").is_file()
        # A broad cleanup of the directory would also remove this other prefix.
        (timers / f"com.other.briefing-rbot-morning.{ext}").write_text("control")

    recompose(manifest)
    for ext in extensions:
        assert not (timers / f"com.rehearsal.briefing-rbot-morning.{ext}").exists()
        assert (timers / f"com.other.briefing-rbot-morning.{ext}").read_text() == "control"


def _predicate() -> str:
    text = REHEARSAL.read_text()
    start = text.index("briefing_event_landed() {")
    return text[start:text.index("\n}\n", start) + 3]


def _landed(root: Path, fleet: str, bot: str) -> bool:
    lib, scripts = root / "lib", REPO / "claudlobby/_runtime_scripts"
    if lib.resolve() != scripts:  # another folder or link there fails here, never unnoticed (#1689)
        lib.symlink_to(scripts)
    r = subprocess.run(["bash", "-c", _predicate() + f'\nbriefing_event_landed "$1" "$2" "$3"', "_",
                        str(root), fleet, bot], capture_output=True, text=True, timeout=60)
    return r.returncode == 0


def _land(root: Path, fleet: str, bot: str, etype: str, source: str, *,
          slot: str = "morning", ts: str = "2026-08-06T12:40:00Z") -> str:
    from claudlobby.plane.emit_api import emit_batch

    (root / "state" / "plane").mkdir(parents=True, exist_ok=True)
    initialize_plane(root)
    out = emit_batch(root, [{"event_type": "system", "emitter": source, "fleet": fleet,
                             "occurred_at": ts, "source_ref": f"fleet-events:sha:{uuid4().hex}",
                             "payload": {"event": etype, "subject_kind": "actor", "subject": f"bot:{fleet}/{bot}",
                                         "data": {"source": source, "legacy_ts": ts,
                                                  "data": {"bot": bot, "slot": slot}}}}])
    assert len(out) == 1 and out[0].status == "committed", out
    return out[0].event_id


def test_public_event_list_identifies_the_current_briefing_dispatch_by_slot(tmp_path, test_cli):
    fleet = "briefing-rehearsal"
    (tmp_path / "local" / fleet).mkdir(parents=True)
    _land(tmp_path, "other-fleet", "rbot", "briefing_dispatched", "briefing")
    _land(tmp_path, fleet, "other", "briefing_dispatched", "briefing")
    _land(tmp_path, fleet, "rbot", "briefing_dispatched", "keepalive")
    _land(tmp_path, fleet, "rbot", "briefing_deferred", "briefing")
    _land(tmp_path, fleet, "rbot", "briefing_dispatched", "briefing", ts="2026-08-05T12:40:00Z")
    morning = _land(tmp_path, fleet, "rbot", "briefing_dispatched", "briefing")
    evening = _land(tmp_path, fleet, "rbot", "briefing_dispatched", "briefing", slot="evening")

    result = subprocess.run(
        [test_cli, "--root", tmp_path, "--fleet", fleet, "--json", "event", "list",
         "--bot", "rbot", "--source", "briefing", "--type", "briefing_dispatched",
         "--since", "2026-08-06T12:39:00Z"],
        env=constructed_env(), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = json.loads(result.stdout)["data"]["items"]
    for row in rows:
        assert (row["fleet"], row["bot"], row["source"], row["type"]) == (
            fleet, "rbot", "briefing", "briefing_dispatched",
        )
    # The CLI filters the dispatches. Slot attribution still needs the payload.
    assert sorted((row["data"]["slot"], row["event_id"]) for row in rows) == [
        ("evening", evening), ("morning", morning),
    ]


def test_the_rehearsal_asks_the_plane_not_a_file():
    text = REHEARSAL.read_text()
    assert 'ls "$BOT_DIR"/data/events' not in text and "fleet-*.jsonl" not in text
    assert 'plane-lookup.py" --root "$1" --events --fleet "$2" --bot "$3"' in text


def test_a_briefing_event_on_the_plane_satisfies_the_fire_assertion(tmp_path):
    _land(tmp_path, "briefing-rehearsal", "rbot", "briefing_dispatched", "briefing")
    assert _landed(tmp_path, "briefing-rehearsal", "rbot")


def test_no_briefing_event_and_no_plane_both_fail_the_assertion(tmp_path):
    assert not _landed(tmp_path, "briefing-rehearsal", "rbot")                 # no plane at all
    _land(tmp_path, "briefing-rehearsal", "rbot", "keepalive_skip", "keepalive")   # the fleet is known, no briefing
    assert not _landed(tmp_path, "briefing-rehearsal", "rbot")


def test_a_deferred_briefing_does_not_satisfy_the_fire_assertion(tmp_path):
    """The assertion names the DISPATCHED event (the R2b-2 spec lens): a timer
    that fired but deferred the briefing did not run the trigger end-to-end."""
    _land(tmp_path, "briefing-rehearsal", "rbot", "briefing_deferred", "briefing")
    assert not _landed(tmp_path, "briefing-rehearsal", "rbot")
