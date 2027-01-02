"""Read one styled tmux capture of the Codex input box. No I/O with the bot."""

from __future__ import annotations

from dataclasses import dataclass
import re

from .pane_state import PaneState, _counts_background


_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_RULE = re.compile("─{8,}")
_MESSAGE = re.compile("msg_[0-9a-f]{32}")


def classify(capture: str, message_id: str = "") -> str:
    """Fail closed on another screen, an unknown theme or an incomplete redraw.

    A footer appears on the resume screen before the session is usable. Also
    the placeholder has the same text as a possible user draft. Require the
    native dim attribute on the placeholder itself. After typing, look only
    inside the current box for this send's own final marker.
    """
    styled = capture.rstrip().splitlines()
    lines = [_SGR.sub("", row).rstrip() for row in styled]
    borders = [i for i, line in enumerate(lines) if _RULE.fullmatch(line)]
    if len(borders) < 2:
        return "unknown"
    top, end = borders[-2:]
    box = lines[top + 1:end]
    footer = lines[end + 1:]
    if (not box or not box[0].startswith("› ") or lines[top] != lines[end]
            or not footer or " · " not in footer[0] or len(footer) > 2):
        return "unknown"
    if any("esc to interrupt" in line.lower() for line in lines[max(0, top - 3):top] + footer):
        return "busy"
    if any(line.strip() in {"Resuming session…", "Starting session…"} for line in lines[:top]):
        return "unknown"
    if message_id:
        if (_MESSAGE.fullmatch(message_id) and len(box) > 1
                and box[-1].strip() == f"⟦plane:{message_id}⟧"):
            return "shown"
        return "unknown"
    if len(box) != 1 or box[0] != "› Ask Codex to do anything":
        return "held"
    if "\x1b[2mAsk Codex to do anything\x1b[0m" not in styled[top + 1]:
        return "held"
    if len(footer) != 2 or "? for shortcuts" not in footer[-1]:
        return "unknown"
    return "empty"


def idle_footer(capture: str) -> str | None:
    """Only the first of the two live footer rows, never conversation text."""
    if classify(capture) != "empty":
        return None
    return _SGR.sub("", capture.rstrip().splitlines()[-2]).strip()


def _frame(capture) -> str | None:
    frame = capture("-e")
    if frame is None or b"\0" in frame:
        return None
    try:
        return frame.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _observe(capture, message_id=""):
    frame = _frame(capture)
    return None if frame is None else classify(frame, message_id)


def stop_wait(capture) -> str | None:
    """A stop needs the original styles to distinguish the idle hint from typed text."""
    frame = _frame(capture)
    if frame is None:
        return "unreadable_screen"
    state = classify(frame)
    if state != "empty":
        return {"busy": "step", "held": "unsent_message"}.get(state, "unreadable_screen")
    footer = [_SGR.sub("", line) for line in frame.rstrip().splitlines()[-2:]]
    if _counts_background(footer):
        return "background_command"
    return None


def read(capture) -> PaneState | None:
    """Never treat a working turn or an unrecognized screen as an empty box."""
    state = _observe(capture)
    if state in ("empty", "held"):
        return PaneState(False, state == "held", state, at_rest=state == "empty", first_use=False)
    if state == "busy":
        return PaneState(True, True, "unknown", at_rest=False, first_use=False)
    return None


@dataclass(frozen=True)
class CodexReader:
    """The locked sender must see this receipt trailer before pressing Enter."""

    message_id: str

    def refusal(self, capture, idle_only):
        if not idle_only or not _MESSAGE.fullmatch(self.message_id):
            return "recipient-unreadable"
        return {"empty": None, "held": "recipient-input-held", "busy": "recipient-busy"}.get(
            _observe(capture), "recipient-unreadable")

    def shown(self, capture, payload):
        state = _observe(capture, self.message_id)
        if state in (None, "busy"):
            return None
        return state == "shown"
