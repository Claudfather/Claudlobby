"""Summarize a saved fleet uptime response and independent canary observations.

Read-only. No service contact, replay, credential access or timing work.
See documentation/baselines/runtime-observations.md for the input contract.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sys

from claudlobby.uptime import WINDOWS


def count(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative count")
    return value


def measurement(value, field):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{field} must be a finite nonnegative measurement")
    return value


def attempts(rows, field):
    if not isinstance(rows, list):
        raise ValueError(f"{field} must be a list of attempts")
    latencies = [measurement(v, field) for v in rows if v not in ("failed", "timeout", None)]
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
    for key in ("fleet", "source_revision", "hardware", "workload"):
        if not isinstance(notes.get(key), str) or not notes[key].strip():
            raise ValueError(f"missing {key}")
    for key in ("fleet", "source_revision"):
        if data.get(key) != notes[key]:
            raise ValueError(f"mismatched {key}")
    roster = notes.get("bots")
    if (not isinstance(roster, dict) or not roster or not isinstance(data.get("bots"), dict)
            or roster.keys() != data["bots"].keys()):
        raise ValueError("mismatched or empty roster")
    window = notes.get("window")
    if not isinstance(window, str) or window not in WINDOWS:
        raise ValueError("unsupported window")
    duration = WINDOWS[window]
    seconds = int(duration.total_seconds())
    try:
        end = datetime.fromisoformat(notes["end_utc"].replace("Z", "+00:00"))
    except (AttributeError, KeyError, ValueError):
        raise ValueError("invalid end_utc") from None
    if end.utcoffset() != timedelta(0):
        raise ValueError("end_utc must be in UTC")

    bots = {}
    for name, labels in roster.items():
        if window not in data["bots"][name]:
            raise ValueError("window missing from fleet uptime")
        sample = data["bots"][name][window]
        seen = count(sample["observed_seconds"], "observed_seconds")
        down = count(sample["down_seconds"], "down_seconds")
        episodes = count(sample["restart_count"], "restart_count")
        if not 0 <= down <= seen <= seconds:
            raise ValueError("inconsistent exposure")
        if (not isinstance(labels, list) or len(labels) != episodes
                or any(label not in ("planned", "unplanned", None) for label in labels)):
            raise ValueError("classify each observed restart episode or mark it missing")
        bots[name] = {
            "observed_seconds": seen, "down_seconds": down,
            "missing_seconds": seconds - seen,
            "unplanned": labels.count("unplanned"), "planned": labels.count("planned"),
            "unclassified": labels.count(None),
            "after_silence": count(sample["restarts_after_silence"], "restarts_after_silence"),
        }

    def total(field):
        return sum(bot[field] for bot in bots.values())

    observed = total("observed_seconds")
    weeks = observed / WINDOWS["7d"].total_seconds()
    # Plane can retain a restart after the bot's last sample is gone.
    # Never use a different bot's observed time for that episode.
    unattributed = any(bot["unplanned"] and not bot["observed_seconds"] for bot in bots.values())
    rate = None
    if weeks and not unattributed and not total("unclassified"):
        rate = total("unplanned") / weeks
    idle = notes["idle"]
    if not isinstance(idle, list) or any(row is not None and not isinstance(row, dict) for row in idle):
        raise ValueError("expected an idle sample list")
    pairs = [{"rss_kib": count(row.get("rss_kib"), "rss_kib"), "load1": measurement(row.get("load1"), "load1")}
             for row in idle if row is not None]
    return {
        "fleet": data["fleet"], "window": window, "possible_bot_seconds": seconds * len(bots),
        "hardware": notes["hardware"], "workload": notes["workload"],
        "source_revision": data["source_revision"], "bots": bots,
        "nominal_start_utc": (end - duration).isoformat(), "nominal_end_utc": end.isoformat(),
        "episodes": {k: total(k) for k in ("unplanned", "planned", "unclassified", "after_silence")},
        "observed_bot_seconds": observed, "missing_bot_seconds": total("missing_seconds"),
        "uptime_fraction": (observed - total("down_seconds")) / observed if observed else None,
        "observed_bot_weeks": weeks,
        "unplanned_per_observed_bot_week": rate,
        "cold": attempts(notes.get("cold"), "cold"), "bridge": attempts(notes.get("bridge"), "bridge"),
        "idle": {"expected": len(idle), "missing": idle.count(None), "samples": pairs},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    args = parser.parse_args()
    try:
        report = summarize(json.load(sys.stdin), json.loads(args.observations.read_text()))
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    except (json.JSONDecodeError, UnicodeError, OSError):
        parser.error("cannot read uptime and observations as JSON")
    except ValueError as exc:
        parser.error(str(exc))
    except (KeyError, TypeError, AttributeError, OverflowError):
        parser.error("incomplete or malformed uptime or observations")


if __name__ == "__main__":
    main()
