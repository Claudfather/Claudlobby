#!/usr/bin/env python3
"""The #1693 canary's CLIENT — and its loss witness.

**The witness is this process's own log, never a query to the plane.** If the
plane is what is lossy, asking the plane whether it lost something is worthless
(dara's binding ruling on #1693). So every line here is written by the client,
on the client's side of the socket, the instant a reply arrives — and it is
compared against the ledger only afterwards, read-only, by a different process.

Each line is `<seq> <event_id> <ok|spooled|refused|error> <elapsed_ns>`.
An id that is written `ok` and then absent
from `ingest_ledger` is a confirmed loss with no ambiguity, because the record
of the acknowledgment does not depend on the daemon having survived to report
it.

Traffic is ACCEPTED, not refused (dara §1, and vera's Check 4): a refused
request never reaches `connect(...)`, so it cannot pay the checkpoint. The
original benchmark on this issue measured refusals and is struck; rebuilding it
here would be rebuilding the invalid instrument.

The event_id minting is IMPORTED from `claudlobby/_runtime_scripts/plane-socket-client.py`, not
re-implemented — the ids in the witness must be the same ids the real door
would have minted, or the cross-check is comparing two different populations.
"""

from __future__ import annotations

import argparse
from collections import Counter
import importlib.util
import json
import sys
import time
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"


def _shipped_client():
    """The real client module, for its id minting (never a second copy)."""
    spec = importlib.util.spec_from_file_location(
        "plane_socket_client", LIB / "plane-socket-client.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _event(seq: int, fleet: str) -> dict:
    """One accepted system event, individually distinguishable by `seq`."""
    return {
        "event_type": "system",
        "emitter": "durability-canary",
        "fleet": fleet,
        "payload": {
            "event": "canary_probe",
            "subject_kind": "actor",
            "subject": f"bot:{fleet}/canary",
            "data": {"seq": seq},
        },
    }


def receipt(resp, ids):
    """An ok frame may just mean the daemon spooled the batch (#1711)."""
    if not isinstance(resp, dict) or resp.get("ok") is not True:
        return "refused"
    rows = resp.get("results")
    if (not isinstance(rows, list) or len(rows) != len(ids) or not rows
            or any(not isinstance(row, dict) or row.get("event_id") != eid
                   or row.get("status") not in ("committed", "duplicate", "spooled")
                   for row, eid in zip(rows, ids))):
        return "error"
    return "spooled" if any(row["status"] == "spooled" for row in rows) else "ok"


def batches(sock, witness, seconds, *, fleet="canaryfleet", batch_size=1, timeout=10.0):
    """Yield only after the client's witness is flushed, so the caller can kill on an ack."""
    from claudlobby.plane.daemon import send_batch

    client = _shipped_client()
    deadline = time.monotonic() + seconds
    seq = 0
    path = Path(sock)
    with open(witness, "a", buffering=1) as w:
        while time.monotonic() < deadline:
            events = client._finalize([_event(seq + i, fleet) for i in range(batch_size)])
            ids = [e["event_id"] for e in events]
            t0 = time.monotonic_ns()
            try:
                verdict = receipt(send_batch(path, events, timeout=timeout), ids)
            except (OSError, ValueError):
                verdict = "error"
            dt = time.monotonic_ns() - t0
            for eid in ids:
                seq += 1
                w.write(f"{seq} {eid} {verdict} {dt}\n")
            yield verdict


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--witness", required=True, help="the client's own log")
    ap.add_argument("--fleet", default="canaryfleet")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--batch-size", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=10.0,
                    help="generous on purpose: this harness measures loss, and a "
                         "client-side deadline miss would be recorded as a "
                         "non-ack rather than as the loss under test")
    args = ap.parse_args()

    counts = Counter(batches(args.socket, args.witness, args.seconds, fleet=args.fleet,
                             batch_size=args.batch_size, timeout=args.timeout))
    print(json.dumps({"sent": sum(counts.values()), "acked": counts["ok"],
                      "spooled": counts["spooled"], "refused": counts["refused"],
                      "errored": counts["error"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
