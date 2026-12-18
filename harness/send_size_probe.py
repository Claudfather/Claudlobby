"""Build and score the byte-exact sends for send-size-probe.sh (#1493, #1876)."""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median_low

# The paste ID belongs to the session. Each block can be read independently.
_TAG = re.compile(r'</?pasted_content id=".{4}">')
_BLOCK = re.compile(r'<pasted_content id=".{4}">(.*?)(?:</pasted_content id="|\Z)', re.S)


def probe_payload(size: int, token: str, filler: str = "varied") -> str:
    """Return one ASCII line. Even a single newline submits an extra turn."""
    if not token.isascii() or "\n" in token or "\r" in token:
        raise ValueError("expected an ASCII marker on a single line")
    head, tail = f"{token}H", f"T{token}"
    room = size - len(head) - len(tail)
    if room < 0:
        raise ValueError("payload too small for the markers")
    if filler == "repeat":
        return head + "z" * room + tail
    if filler == "ident2":
        # Put the marker *inside* the repeated block to align it with the cap.
        unit = " ordinary numbered line of dispatch-like text | "
        block = head + "".join(f"{token}{i:04d}{unit}" for i in range(900 // len(unit) + 1))
        return (block[:900] * (size // 900 + 1))[:size - len(tail)] + tail
    if filler != "varied":
        raise ValueError(f"unknown filler {filler}")
    count = room // (len(token) + 5) + 1
    body = "".join(f"{token}{i:04d}_" for i in range(count))
    return head + body[:room] + tail


def classify_arrival(payload: str, arrived: str) -> str:
    if arrived == payload:
        return "whole"
    if arrived and payload.endswith(arrived):
        return "head-lost"
    if arrived and payload.startswith(arrived):
        return "tail-lost"
    return "other"


def paste_unwrap(record: str) -> str:
    return _TAG.sub("", record).replace("\n", "")


def paste_spans(payload: str, record: str) -> str:
    """Report exclusive byte offsets, including blocks foreign to the payload."""
    spans = []
    sent = payload.encode()
    for match in _BLOCK.finditer(record):
        inner = match[1].replace("\n", "").encode()
        start = sent.find(inner)
        spans.append(f"{start}-{start + len(inner)}" if inner and start >= 0 else f"?+{len(inner)}")
    return ",".join(spans) or "-"


def measure(payload: str, record: str) -> tuple[str, int, str]:
    arrived = paste_unwrap(record)
    return classify_arrival(payload, arrived), len(arrived.encode()), paste_spans(payload, record)


def render_table(arm: str, rows: Path) -> str:
    """Read the original five fields plus the optional paste spans from #1876."""
    groups = defaultdict(list)
    for line in rows.read_text().splitlines():
        name, size, _, verdict, arrived, *extra = line.split("\t")
        if name == arm:
            spans = extra[0] if extra and extra[0] else "-"
            groups[size].append((verdict, int(arrived), spans))

    fmt = "  %-6s %4s %6s %10s %10s %7s %6s %16s %8s  %s"
    verdicts = ("whole", "head-lost", "tail-lost", "absent", "other")
    lines = [fmt % ("size", "n", *verdicts, "median arrived", "wrapped", "pasted")]
    for size in sorted(groups, key=int):
        cells = groups[size]
        counts = Counter(v for v, _, _ in cells)
        losses = [n for v, n, _ in cells if v == "head-lost"]
        spans = Counter(s for _, _, s in cells)
        lines.append(fmt % (
            size, len(cells), *(counts[v] for v in verdicts),
            median_low(losses) if losses else "-", len(cells) - spans["-"], spans.most_common(1)[0][0],
        ))
    return "\n".join(lines)


def main(args: list[str]) -> int:
    match args:
        case ["payload", size, token, filler]:
            try:
                print(probe_payload(int(size), token, filler), end="")
            except ValueError as exc:
                print(exc, file=sys.stderr)
                return 2
        case ["control", payload]:
            print(classify_arrival(payload, sys.stdin.buffer.read().decode("utf-8")))
        case ["measure", payload]:
            record = sys.stdin.buffer.read().decode("utf-8")
            print(*measure(payload, record), sep="\t")
        case ["table", arm, rows]:
            print(render_table(arm, Path(rows)))
        case _:
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
