"""Summarize a saved fleet uptime response and independent canary observations.

Read-only. No service contact, replay, credential access or timing work.
See documentation/baselines/runtime-observations.md for the input contract.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys

from claudlobby.uptime import WINDOWS


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative count")
    return value


def measurement(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("expected a finite nonnegative measurement")
    return value


def attempts(rows):
    if not isinstance(rows, list):
        raise ValueError("expected an attempt list")
    latencies = [measurement(v) for v in rows if v not in ("failed", "timeout", None)]
    return {
        "attempted": len(rows), "ready": len(latencies), "latency_seconds": latencies,
        "failed": rows.count("failed"), "timeouts": rows.count("timeout"),
        "missing": rows.count(None),
        "confirmed_ready_fraction": len(latencies) / len(rows) if rows else None,
    }


def summarize(response, notes):
    if response["command"] != "fleet.uptime" or response["ok"] is not True:
        raise ValueError("need a successful fleet uptime response")
    data = response["data"]
    window = notes["window"]
    duration = WINDOWS[window]
    end = datetime.fromisoformat(notes["end_utc"].replace("Z", "+00:00"))
    if end.tzinfo is None or end.utcoffset() != timezone.utc.utcoffset(end):
        raise ValueError("record the window end in UTC")
    roster = notes["bots"]
    if (not isinstance(roster, dict) or not roster or not isinstance(data["bots"], dict)
            or roster.keys() != data["bots"].keys()
            or any(not isinstance(notes[key], str) or not notes[key].strip()
                   for key in ("fleet", "source_revision", "hardware", "workload"))
            or any(data[key] != notes[key] for key in ("fleet", "source_revision"))):
        raise ValueError("missing context or mismatched fleet, revision or roster")

    bots = {}
    for name, labels in roster.items():
        sample = data["bots"][name][window]
        seen = count(sample["observed_seconds"])
        down = count(sample["down_seconds"])
        episodes = count(sample["restart_count"])
        if not 0 <= down <= seen <= duration.total_seconds():
            raise ValueError("inconsistent exposure")
        if (not isinstance(labels, list) or len(labels) != episodes
                or any(label not in ("planned", "unplanned", None) for label in labels)):
            raise ValueError("classify each observed restart episode or mark it missing")
        bots[name] = {
            "observed_seconds": seen, "down_seconds": down,
            "missing_seconds": int(duration.total_seconds()) - seen,
            "unplanned": labels.count("unplanned"), "planned": labels.count("planned"),
            "unclassified": labels.count(None),
            "after_silence": count(sample["restarts_after_silence"]),
        }

    def total(field):
        return sum(bot[field] for bot in bots.values())

    observed = total("observed_seconds")
    weeks = observed / WINDOWS["7d"].total_seconds()
    idle = notes["idle"]
    if not isinstance(idle, list):
        raise ValueError("expected an idle sample list")
    pairs = [{"rss_kib": count(row["rss_kib"]), "load1": measurement(row["load1"])}
             for row in idle if row is not None]
    return {
        "hardware": notes["hardware"], "workload": notes["workload"],
        "source_revision": data["source_revision"], "bots": bots,
        "start_utc": (end - duration).isoformat(), "end_utc": end.isoformat(),
        "observed_bot_seconds": observed, "missing_bot_seconds": total("missing_seconds"),
        "uptime_fraction": (observed - total("down_seconds")) / observed if observed else None,
        "observed_bot_weeks": weeks,
        "unplanned_per_observed_bot_week": (
            total("unplanned") / weeks if weeks and not total("unclassified") else None),
        "cold": attempts(notes["cold"]), "bridge": attempts(notes["bridge"]),
        "idle": {"expected": len(idle), "missing": idle.count(None), "samples": pairs},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    args = parser.parse_args()
    try:
        report = summarize(json.load(sys.stdin), json.loads(args.observations.read_text()))
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError) as exc:
        parser.error(f"cannot summarize observations ({type(exc).__name__})")


if __name__ == "__main__":
    main()
