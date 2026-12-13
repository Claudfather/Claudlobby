"""Audit the offline report against the same keepalive metrics as fleet uptime."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from claudlobby.uptime import WINDOWS, compute_metrics
from harness import reliability_baseline as baseline
from tests.conftest import constructed_env


@pytest.fixture
def receipts():
    end = datetime(2026, 1, 8, tzinfo=timezone.utc)

    def sample(*rows):
        entries = [(end - timedelta(seconds=age), state) for age, state in rows]
        return {"24h": compute_metrics(entries, WINDOWS["24h"], now=end)}

    response = {"command": "fleet.uptime", "ok": True, "data": {
        "fleet": "example", "source_revision": "a" * 40, "bots": {
            "one": sample((180, "IDLE"), (120, "DOWN"), (119, "RESTART"),
                          (115, "RESTART"), (60, "BUSY")),
            "two": sample((86500, "IDLE"), (2400, "RESTART"), (60, "IDLE"))}}}
    notes = dict(fleet="example", source_revision="a" * 40, hardware="control", workload="offline",
                 end_utc="2026-01-08T00:00:00Z", window="24h", bots={"one": ["unplanned"], "two": []},
                 cold=[2.4, 4, "timeout", "failed", None], bridge=[],
                 idle=[dict(rss_kib=3456, load1=0.3), None])
    return response, notes


def test_exposure_is_weighted_and_kicks_are_not_episodes(receipts):
    report = baseline.summarize(*receipts)
    assert report["nominal_start_utc"] == "2026-01-07T00:00:00+00:00"
    assert report["window"] == "24h" and report["fleet"] == "example"
    assert report["possible_bot_seconds"] == 2 * 86400
    assert report["episodes"] == dict(planned=0, unplanned=1, unclassified=0, after_silence=1)
    assert report["observed_bot_seconds"] == 240
    assert report["missing_bot_seconds"] == 2 * 86400 - 240
    assert report["uptime_fraction"] == 0.75
    assert report["unplanned_per_observed_bot_week"] == 604800 / 240
    assert report["bots"]["two"]["after_silence"] == 1
    assert report["cold"] == dict(attempted=5, ready=2, latency_seconds=[2.4, 4],
                                  failed=1, timeouts=1, missing=1, confirmed_ready_fraction=0.4)
    assert report["bridge"]["confirmed_ready_fraction"] is None
    assert report["idle"] == dict(expected=2, missing=1, samples=[dict(rss_kib=3456, load1=0.3)])


@pytest.mark.parametrize("label,rate", [(None, None), ("planned", 0)])
def test_unclassified_episodes_withhold_the_rate(receipts, label, rate):
    receipts[1]["bots"]["one"] = [label]
    assert baseline.summarize(*receipts)["unplanned_per_observed_bot_week"] == rate


def test_an_unobserved_restart_cannot_borrow_another_bots_exposure(receipts):
    response, notes = receipts
    end = datetime(2026, 1, 8, tzinfo=timezone.utc)
    # A retained event can outlive its samples. The reader counts that
    # first episode even when there is no earlier up record.
    response["data"]["bots"]["two"]["24h"] = compute_metrics(
        [(end - timedelta(minutes=1), "RESTART")], WINDOWS["24h"], now=end)
    notes["bots"]["two"] = ["unplanned"]
    report = baseline.summarize(response, notes)
    assert report["episodes"]["unplanned"] == 2
    assert report["observed_bot_seconds"] == 180
    assert report["bots"]["two"]["observed_seconds"] == 0
    assert report["unplanned_per_observed_bot_week"] is None


def test_empty_window_is_not_perfect_uptime(receipts):
    response, notes = receipts
    for bot, values in response["data"]["bots"].items():
        values["24h"] = compute_metrics([], WINDOWS["24h"])
        notes["bots"][bot] = []
    report = baseline.summarize(response, notes)
    assert report["missing_bot_seconds"] == 2 * 86400
    assert report["uptime_fraction"] is report["unplanned_per_observed_bot_week"] is None


@pytest.mark.parametrize("change,reason", [
    ({"source_revision": "b" * 40}, "source_revision"), ({"fleet": "different"}, "fleet"),
    ({"end_utc": "2026-01-02"}, "UTC"), ({"end_utc": "2026-01-02T00:00:00+01:00"}, "UTC"),
    ({"bots": {"one": ["unplanned"]}}, "roster"), ({"bots": {"one": [], "two": []}}, "classify"),
    ({"bots": {"one": ["kick"], "two": []}}, "classify"),
    ({"window": "9d"}, "unsupported window"), ({"window": "30d"}, "window missing"),
    ({"cold": [-1]}, "cold"), ({"cold": ["missing"]}, "cold"), ({"bridge": [True]}, "bridge"),
    ({"idle": [{"rss_kib": 1, "load1": float("inf")}]}, "load1"), ({"idle": ["bad"]}, "idle"),
])
def test_refuse_mixed_or_invalid_evidence(receipts, change, reason):
    response, notes = receipts
    with pytest.raises(ValueError, match=reason):
        baseline.summarize(response, {**notes, **change})


@pytest.mark.parametrize("field,value,reason", [
    ("down_seconds", 181, "exposure"), ("restart_count", -1, "restart_count"),
])
def test_invalid_uptime_metrics(receipts, field, value, reason):
    receipts[0]["data"]["bots"]["one"]["24h"][field] = value
    with pytest.raises(ValueError, match=reason):
        baseline.summarize(*receipts)


def test_read_only_cli(receipts, tmp_path):
    response, notes = receipts
    path = tmp_path / "notes.json"
    path.write_text(json.dumps(notes))
    for ok in (True, False):
        response["ok"] = ok
        run = subprocess.run([sys.executable, Path(baseline.__file__), path],
                             input=json.dumps(response), env=constructed_env(), text=True, capture_output=True)
        if ok:
            assert run.returncode == 0, run.stderr
            assert json.loads(run.stdout) == baseline.summarize(response, notes)
        else:
            assert run.returncode == 2 and not run.stdout
