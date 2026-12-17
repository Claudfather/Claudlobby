"""Plan one boot-strand run before the sampler touches the probe.

An interleaved run starts with two header lines, the replay seed and the
normalized arms. Both modes then emit kind, block, position, arm and order
separated by the sampler's unit separator. An empty arm leaves the knob alone.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
from collections.abc import Iterator


def parse_arms(axis: str, values: str) -> list[str]:
    if not values:
        return []

    # The boot loop owns only the swept knob. Trace runs can fix settle time.
    if axis == "trace":
        flag, knob = "--trace-arms", "PANE_VERIFY_TRACE"
        hint = "drop --trace-arms."
    else:
        flag, knob = "--arms", "PANE_SEND_SETTLE_S"
        hint = "drop --arms to sample that single arm."
    if override := os.getenv(knob):
        raise ValueError(
            f"REFUSED: {flag} sweeps {knob}, but it is also set in the environment ({override}).\n"
            f"  One fact, two sources. Unset it, or {hint}"
        )

    arms = []
    # Commas plus the shell's three word separators.
    for value in re.findall(r"[^, \t\n]+", values):
        if axis == "trace":
            if value not in ("on", "off"):
                raise ValueError(f'bad --trace-arms value: {value} (expected "on off")')
        else:
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]*)?|\.[0-9]+", value):
                raise ValueError(
                    f'bad --arms value: {value} (settle seconds, e.g. "0.3 1.5 6.0")'
                )
            # Match the original awk %g before checking for duplicates.
            value = f"{float(value):g}"
        if value in arms:
            raise ValueError(
                f"REFUSED: {flag} repeats {value}. One block is one boot per arm, "
                "so a repeat makes that unverifiable."
            )
        arms.append(value)
    if len(arms) < 2:
        raise ValueError(
            f"REFUSED: {flag} needs at least 2 arms — there is nothing to interleave with one.\n"
            f"  Drop {flag} and set {knob} to sample a single arm."
        )
    return arms


def _bash_remainder(value: int, divisor: int) -> int:
    """Bash division truncates toward zero, including after signed overflow."""
    return value % divisor if value >= 0 else -(-value % divisor)


def build_boot_plan(
    blocks: int, arms: list[str], state: int
) -> Iterator[tuple[str, ...]]:
    """One warm-up per run, then one boot per arm in each block."""
    yield "warmup", "", "", arms[0] if arms else "", ""
    for block in range(blocks):
        if not arms:
            yield "sample", "", "", "", ""
            continue

        # Replay historical runs exactly. Fisher-Yates starts each block in
        # declaration order, but the same LCG advances across all blocks.
        order = arms.copy()
        for i in range(len(order) - 1, 0, -1):
            # The first step can overflow Bash's signed 64-bit arithmetic
            # when replaying a user-supplied seed. Later steps fit.
            raw = state * 1103515245 + 12345
            signed = (raw + 2**63) % 2**64 - 2**63
            state = _bash_remainder(signed, 2**31)
            j = _bash_remainder(state, i + 1)
            order[i], order[j] = order[j], order[i]
        label = " ".join(order)
        for pos, arm in enumerate(order):
            yield "sample", str(block), str(pos), arm, label


def main(blocks: str, axis: str, values: str, seed: str) -> None:
    arms = parse_arms(axis, values)
    state = 0
    if arms:
        seed = seed or str(secrets.randbits(30))
        # Bash arithmetic read a leading zero as octal. Preserve old replays.
        if not re.fullmatch(r"0[0-7]*|[1-9][0-9]*", seed):
            raise ValueError(f"bad --seed: {seed}")
        state = int(seed, 8 if seed.startswith("0") else 10)
        print(seed)
        print(" ".join(arms))
    for row in build_boot_plan(int(blocks), arms, state):
        print("\x1f".join(row))


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except ValueError as exc:
        sys.exit(str(exc))
