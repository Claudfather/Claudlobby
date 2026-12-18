"""Private #729 token-efficiency dry matrix for ab-comms-eval.sh.

The shell owns the experiment and spend gates, scratch root and composition.
Here the pinned battery supplies every synthetic dispatch. The shared usage
reader and verdict module measure and judge those transcripts in one process.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import time

from claudlobby import transcript_usage

# Load the same sibling as ab-coverage-verdict.py, including its stopping rule.
_spec = importlib.util.spec_from_file_location(
    "ab_comms_verdict", Path(__file__).with_name("ab-comms-verdict.py")
)
verdict = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verdict)

DEFAULT_TASKS = "T1 T2 T3 T4 T5 T6"


def resolve_tasks(selection: str) -> str:
    if not selection:
        return DEFAULT_TASKS
    if selection.isascii() and selection.isdigit():
        return " ".join(DEFAULT_TASKS.split()[:int(selection)])
    return selection.replace(",", " ")


def write_battery(path, tasks):
    """Pin the exact F2 stubs before running the first cell."""
    battery = [
        {
            "id": task,
            "dispatch": (
                f"STUB dispatch for {task} -- F2-pending "
                "(real deterministic task content awaits ratification)"
            ),
            "must_persist": "",
        }
        for task in tasks
    ]
    path.write_text(json.dumps({"tasks": battery}, indent=2, sort_keys=True) + "\n")
    return battery, hashlib.sha256(path.read_bytes()).hexdigest()


def json_line(record):
    return json.dumps(record, separators=(",", ":")) + "\n"


def synth_transcript(directory, index, rep, variant, dispatch, model):
    # WITH trims fresh tokens and adds the protocol's standing cache weight.
    base = 800 + index * 400
    treatment = variant == "with"
    usage = {
        "input_tokens": base * 3 * 88 // 100 if treatment else base * 3,
        "output_tokens": base * 70 // 100 + rep * 10 if treatment else base + rep * 40,
        "cache_creation_input_tokens": base // 2 + (60 if treatment else 0),
        "cache_read_input_tokens": base * 20 + rep * 100 + (400 if treatment else 0),
    }
    cell = f"t{index}-{variant}-r{rep}"
    user = {"type": "user", "message": {"role": "user", "content": dispatch}}
    assistant = {
        "type": "assistant",
        "isSidechain": False,
        "sessionId": f"dry-{cell}",
        "message": {"model": model, "usage": usage},
    }
    path = directory / f"{cell}.jsonl"
    path.write_text(json_line(user) + json_line(assistant))
    return path


def run_cell(directory, task, index, rep, variant, model):
    start = int(time.time())
    path = synth_transcript(directory, index, rep, variant, task["dispatch"], model)
    wall = int(time.time()) - start
    usage = transcript_usage.parse_file(str(path)).main.to_dict()
    return {
        "task": task["id"],
        "variant": variant,
        "rep": rep,
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "cache_creation_input_tokens": usage["cache_creation_input_tokens"],
        "cache_read_input_tokens": usage["cache_read_input_tokens"],
        "protocol_sensitive": usage["protocol_sensitive"],
        "cost_weighted_total": usage["cost_weighted_total"],
        "turns": usage["turns"],
        "messages": len(path.read_text().splitlines()),
        "wall_s": wall,
        "model": "|".join(usage["models"]) or "-",
        # F2 has no rubric or must_persist facts yet. Dry sessions have no
        # report ledger or posts to check, and unscored quality never passes.
        "quality": {"gate": "unscored", "scorer": "stub", "note": "F2-pending"},
        "mech_ok": True,
    }


def run_matrix(args, battery, pins):
    directory = args.root / "transcripts"
    directory.mkdir()
    weights = transcript_usage.WEIGHTS
    (args.root / "weights.json").write_text(json.dumps(weights) + "\n")
    rows = []
    completed = 0
    reps = args.reps
    with (args.root / "results.jsonl").open("w") as results:
        while True:
            for rep in range(completed + 1, reps + 1):
                for index, task in enumerate(battery, 1):
                    for variant in ("without", "with"):
                        row = run_cell(directory, task, index, rep, variant, args.model)
                        results.write(json_line(row))
                        rows.append(row)
            doc, straddles = verdict.compute(
                rows,
                threshold=args.threshold.strip(),
                cost_threshold=args.cost_threshold,
                reps_now=reps,
                reps_max=args.reps_max,
                weights=weights,
                pins_extra=pins,
            )
            if not straddles or reps >= args.reps_max:
                break
            completed = reps
            reps += 1
    (args.root / "verdict.json").write_text(json.dumps(doc, indent=2))
    print(f"\n=== verdict (reps={reps}) ===")
    print(verdict.render_table(doc))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--tasks", required=True)
    parser.add_argument("--reps", type=int, required=True)
    parser.add_argument("--reps-max", type=int, required=True)
    parser.add_argument("--threshold", required=True)
    parser.add_argument("--cost-threshold", type=float, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--claude-version", choices=["dry-run"], required=True)
    parser.add_argument("--proto-hash", required=True)
    parser.add_argument("--proto-placeholder", choices=["0", "1"], required=True)
    parser.add_argument("--harness-revision", required=True)
    parser.add_argument("--composed-without", required=True)
    parser.add_argument("--composed-with", required=True)
    args = parser.parse_args(argv)
    marker = args.root / ".claudlobby-harness-root"
    if (marker.is_symlink() or not marker.is_file()
            or marker.read_text().strip() != str(args.root.resolve())):
        parser.error("expected a marked disposable harness directory")

    tasks = resolve_tasks(args.tasks)
    print(f"tasks: {tasks}   reps: {args.reps} (max {args.reps_max})   "
          f"threshold: {args.threshold or '<none: INCONCLUSIVE>'}")
    battery, digest = write_battery(args.root / "battery.json", tasks.split())
    pins = {
        "claude_version": args.claude_version,
        "protocol_file_sha256": args.proto_hash,
        "protocol_is_placeholder": args.proto_placeholder == "1",
        "battery_sha256": digest,
        "harness_revision": args.harness_revision or None,
        "composed_sha256": {"without": args.composed_without, "with": args.composed_with},
    }
    run_matrix(args, battery, pins)


if __name__ == "__main__":
    main()
