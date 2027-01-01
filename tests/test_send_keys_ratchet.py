"""#2036: every keystroke into a bot's pane goes through the pane's send lock.

A bare ``send-keys`` outside the locked helpers types into a pane without its
lock, which is the #2036 interleave. Two slipped in between the lock's design and
its landing, the held-delivery repair's Enter (#2105) and bot interrupt's Escape,
and nothing failed (vera's #2040 review: no test scans for a bare send-keys).

So every non-comment line that runs ``send-keys`` in the runtime scripts, and in
the Python package and its embedded shell, must sit in a function named below, each of which
runs with the recipient's lock held. A new one anywhere else fails here until it
goes through ``pane_send_key`` or ``pane_send_verified``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SOURCES = sorted([*(REPO / "claudlobby/_runtime_scripts").glob("*.sh"),
                  *(REPO / "claudlobby/_runtime_scripts").glob("*.py"),
                  *(REPO / "claudlobby").rglob("*.py")])

# (file, enclosing function) -> why its keystrokes are under the lock.
LOCKED = {
    ("pane_send.py", "_control"): "interrupt takes the recipient lock before sending Escape",
    ("pane_send.py", "_submit_locked"): "the CLI and scripted callers both hold the recipient lock",
    ("pane_send.py", "_finish_locked"): "Enter under the original CLI or scripted sender lock",
    ("pane_send.py", "_leave_mode"): "cancel only under the sender or repair lock",
    ("pane_send.py", "_key_locked"): "pane_send_key and held_press_tick both take the recipient lock",
    ("pane_send.py", "_repair_locked"): "run under the same lock as the original send",
}

_FUNC = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*[{(]?\s*$")
_PY_FUNC = re.compile(r"^def ([A-Za-z_][A-Za-z0-9_]*)\(")


def _sends(text: str):
    """(enclosing function or None, line number) for each line that runs send-keys.

    Both the shell and Python helpers here have indented bodies. A line
    starting in column zero ends the preceding function."""
    func = None
    for number, line in enumerate(text.splitlines(), 1):
        if line and not line[0].isspace() and not line.startswith("#"):
            opened = _FUNC.match(line) or _PY_FUNC.match(line)
            func = opened.group(1) if opened else None
        if "send-keys" in line and not line.lstrip().startswith("#"):
            yield func, number


def test_every_send_keys_runs_under_the_send_lock():
    bare = [f"{path.relative_to(REPO)}:{number} in {func or 'top level'}"
            for path in SOURCES
            for func, number in _sends(path.read_text(encoding="utf-8"))
            if (path.name, func) not in LOCKED]
    assert bare == [], "send-keys outside the pane's send lock (route it through pane_send_key):\n" + "\n".join(bare)


def test_the_scan_finds_a_planted_bare_send():
    """The positive control: a scan that never fires passes the check above."""
    planted = ("helper() {\n    bot_tmux s send-keys -t x Enter\n}\n"
               "bot_tmux s send-keys -t x Escape\n"
               "# bot_tmux s send-keys in a comment\n"
               "boxed() (\n    tmux send-keys -t x C-c\n)\n"
               "def send():\n    run('send-keys')\nrun('send-keys')\n")
    assert list(_sends(planted)) == [("helper", 2), (None, 4), ("boxed", 7), ("send", 10), (None, 11)]


def test_every_listed_function_still_sends_keys():
    """An entry whose function was renamed or emptied allows nothing; keep the list true."""
    found = {(path.name, func) for path in SOURCES for func, _ in _sends(path.read_text(encoding="utf-8"))}
    assert sorted(set(LOCKED) - found) == []
