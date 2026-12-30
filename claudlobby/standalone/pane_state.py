"""Read Claude Code's input area from one tmux capture. No terminal or process I/O."""

from __future__ import annotations

import re
from typing import NamedTuple


_PROMPT = re.compile(r"^[ \t\r\v\f]*[❯>]")
_PADDING = " \t\u00a0"
_RULE = re.compile(r"[ \t─]*─[ \t─]*$")
_MORE = re.compile(r"^─+ ↑ [0-9]+ more ")
# Match the activity glyph and ellipsis on one line. The displayed verb
# changes across releases, and many turns never display the interrupt hint.
_BUSY = re.compile(r"[Ee]sc to interrupt|^[^\x00-\x7f] +[A-Z][^ (\n]*…(?: \(|$)", re.M)
_IDLE = re.compile(r"[>❯].{0,3}$|Remote Control act|Enter.*to close|Yes/No|Allow|Deny|y/n\b|\$\s*$", re.M)
_NUMBERED = re.compile(r"[0-9]{1,2}\. ")
_CANCEL = re.compile(r"[ \t]*(?:Enter to confirm · )?Esc to (?:cancel|go back)[ \t]*$")
_HINT = re.compile(r'Try ".*"|Press up to edit queued messages|(?:Resend your|Send a) message to try again')
_LINK = re.compile(r"\x1b\]8;[^\x1b]*\x1b\\")
_SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def is_busy(frame: str) -> bool:
    return bool(_BUSY.search(frame))


class PaneState(NamedTuple):
    busy: bool
    held: bool
    place: str
    at_rest: bool
    first_use: bool

    def refusal(self, idle_only: bool) -> str | None:
        if idle_only and self.busy:
            return "recipient-busy"
        if self.first_use:
            return "recipient-first-use"
        if self.held:
            return "recipient-input-held"
        if self.place == "menu":
            return "recipient-menu-open"
        return None

    def box(self, *, busy: bool = False) -> str:
        """Only a retry requires a quiet turn. A normal read checks for prior input."""
        if busy and self.busy:
            return "busy"
        return "held" if self.held else "empty"


def _style(codes: str, faint: bool, inverse: bool) -> tuple[bool, bool]:
    parts = iter(codes.split(";"))
    for code in parts:
        if code in ("38", "48", "58"):
            # A palette index or RGB component can itself be 2 or 7.
            for _ in range(1 if next(parts, "") == "5" else 3):
                next(parts, None)
        elif code in ("", "0"):
            faint = inverse = False
        elif code in ("2", "22"):
            faint = code == "2"
        elif code in ("7", "27"):
            inverse = code == "7"
    return faint, inverse


def marked_capture(frame: str) -> str | None:
    """Mark a wholly faint suggestion after a normal prompt as a Try hint.

    A cursor can invert the first byte. Mixed or authored text stays held.
    Unknown controls require a plain capture of the same target.
    """
    lines = []
    faint = inverse = False
    hint = None
    for raw in _LINK.sub("", frame).split("\n"):
        parts = _SGR.split(raw)
        line = "".join(parts[::2]).rstrip(" ")
        if any(c in line for c in "\x0e\x0f\x1b"):
            return None
        lines.append(line)
        prompt = _PROMPT.match(line)
        cursor = 0
        runs = []
        for i in range(0, len(parts), 2):
            if i:
                faint, inverse = _style(parts[i-1], faint, inverse)
            if not prompt:
                continue
            part = parts[i]
            end = cursor + len(part)
            if cursor < prompt.end() <= end:
                faint_sign = faint
            words = part[max(0, prompt.end() - cursor):].translate(_WITHOUT_PADDING)
            if words:
                runs.append("f" if faint else "i" if inverse and len(words.encode()) == 1 else "t")
            cursor = end
        if prompt:
            hint = None
            if not faint_sign and re.fullmatch("i?f+", "".join(runs)):
                words = line[prompt.end():].lstrip(_PADDING)
                if not (_NUMBERED.match(words) or re.search(r"\[[A-Za-z. ]* #[0-9]", words)
                        or re.fullmatch(r'Try ".*"', words)):
                    hint = len(lines) - 1, line[:-len(words)] + f'Try "{words}"'
    if hint is not None:
        lines[hint[0]] = hint[1]
    return "\n".join(lines)


_WITHOUT_PADDING = str.maketrans("", "", _PADDING)


def read_frame(capture) -> str | None:
    """Use the same styled read and plain fallback before and under the lock."""
    for flags in (("-e",), ()):
        raw = capture(*flags)
        if raw is None:
            continue
        try:
            frame = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if "\x00" in frame:
            return None
        if flags:
            frame = marked_capture(frame)
            if frame is None:
                continue
        return frame
    return None


def read(capture) -> PaneState | None:
    frame = read_frame(capture)
    return None if frame is None else classify(frame)


def first_use_screen(lines: list[str]) -> str | None:
    """Recognize the four first-run prompts only while they are the current screen."""
    last = previous = ""
    screen = None
    for row in lines:
        line = row.strip(" \t\r")
        if "───" in line or "▔▔▔" in line:
            screen = None
        elif (line == "To change this later, run /theme"
              and previous == "Choose the text style that looks best with your terminal"):
            screen = "text-style"
        elif line in ("Security notes", "Security notes:"):
            screen = "security-notes"
        elif re.fullmatch(r"Trust this (folder|repository)[^?]*[?]", line):
            screen = "trust-folder"
        elif line == "Allow external CLAUDE.md file imports?":
            screen = "outside-files"
        previous = line
        if line:
            last = line
    if screen == "security-notes" and not last.startswith("Press Enter to continue"):
        return None
    if screen in ("trust-folder", "outside-files") and not last.startswith("enter to confirm"):
        return None
    return screen


def input_draw(frame: str) -> str | None:
    """Only a blank startup screen can still prove a lost pre-draw send."""
    if not frame.strip(" \t\r\v\f\n"):
        return None
    return "drawn" if any(_PROMPT.match(line) for line in frame.split("\n")) else "unverified"


def _input(frame: str):
    """Locate the last prompt and any visible tail of a box taller than the pane."""
    lines = frame.rstrip("\n").split("\n")
    prompt = border = rule = None
    for index, line in enumerate(lines):
        if _MORE.match(line):
            # An expanded box hides its prompt. Only a new prompt in column
            # zero below this border can make it part of the transcript.
            border, rule = index, None
        elif rule is None and _RULE.fullmatch(line):
            rule = index
        if _PROMPT.match(line):
            prompt = index
            if line.startswith(("❯", ">")):
                border = None

    tail = []
    if rule is not None and (prompt is None or border is not None):
        start = 0 if border is None else border + 1
        tail = lines[start:rule]
    return lines, prompt, tail


def _prompt_state(lines, prompt):
    """Only the visible prompt. A taller box can also leave a tail without a prompt."""
    first = lines[prompt].lstrip(_PADDING + "❯>").rstrip(_PADDING) if prompt is not None else ""
    below = lines[prompt + 1:] if prompt is not None else []
    menu = bool(_NUMBERED.match(first))
    if first and not menu:
        # A cancel instruction in authored text is not a menu footer.
        bottom = next((i for i, row in enumerate(below) if _RULE.fullmatch(row)), len(below))
        menu = any(_CANCEL.fullmatch(row) for row in below[bottom + 1:])
    kind = "menu" if menu else "held" if first and not _HINT.fullmatch(first) else "empty"
    return first, below, kind


def _numbered_menu(frame: str) -> bool:
    """A person needs stronger evidence than a sender that must avoid typing into a menu.

    Look for a number next to the selected option. A closing rule after the options
    belongs to an input box, so a typed list does not count.
    """
    lines = frame.replace("\u00a0", " ").split("\n")
    options = [(i, int(m[2]), bool(m[1])) for i, line in enumerate(lines)
               if (m := re.match(r"^[ \t]*(❯ +)?([0-9]{1,2})\. ", line)) and int(m[2])]
    selected = next((i for i in reversed(range(len(options))) if options[i][2]), None)
    if selected is None:
        return False
    last, number, _ = options[selected]
    adjacent = selected > 0 and options[selected - 1][1] == number - 1
    for row, value, _ in options[selected + 1:]:
        if value != number + 1:
            break
        adjacent = True
        last, number = row, value
    return adjacent and not any("───" in line for line in lines[last + 1:])


def classify(frame: str) -> PaneState:
    """A menu can have no pending input yet be unsafe for automatic delivery."""
    lines, prompt, rows = _input(frame)
    tail = any(row.strip(_PADDING + "\r") for row in rows)

    first, below, kind = _prompt_state(lines, prompt)
    menu = kind == "menu"
    held = tail or kind == "held"
    if menu:
        place = "menu"
    elif tail:
        place = "held"
    elif below and below[0].startswith("──"):
        place = "held" if held else "empty"
    elif any(row.startswith("──") for row in below):
        place = "held"
    else:
        place = "none"
    busy = is_busy(frame)
    first_use = first_use_screen(lines) is not None
    at_rest = (prompt is not None and not (held or menu or busy or first_use)
               and (bool(_IDLE.search(frame)) or bool(first and _HINT.fullmatch(first)
                    and first != "Press up to edit queued messages")))
    return PaneState(busy, held, place, at_rest, first_use)


_CHIP = re.compile(rb"\[Pastedtext#[0-9]+(?:\+[0-9]+lines?)?\]")
_MATCH_BYTES = 12
_WITHOUT_PADDING_AND_BREAKS = str.maketrans("", "", _PADDING + "\r\n")


def _squeeze(text: str) -> bytes:
    return text.translate(_WITHOUT_PADDING_AND_BREAKS).encode()


def _empty_prompt(lines, prompt, payload):
    # Indented prompt signs may belong to wrapped input. A blank first row
    # alone cannot rule out a draft beginning with a newline.
    row = lines[prompt]
    if not row.startswith(("❯", ">")):
        return False
    first = row[1:].replace("\u00a0", " ").lstrip()
    if not first:
        return prompt + 1 < len(lines) and lines[prompt + 1].startswith("─")
    return first.startswith('Try "') and first.endswith('"') and not payload.lstrip().startswith('Try "')


def _visible_payload(rows: list[str], payload: str) -> str:
    """#1082. Any wrapped line can identify the full payload, even past its prefix."""
    if b"[Pastedtext" in _squeeze("".join(rows)):
        return "held"
    if not payload:
        return "no-payload"
    floor = min(12, len(payload))
    visible = [row.lstrip(_PADDING + "❯>").rstrip(_PADDING) for row in rows]
    if any(len(text) >= floor and text in payload for text in visible):
        return "held"
    # Only the input line can distinguish a partial drawing from an empty
    # box. The footer and rule usually clear the length floor on their own.
    if not visible[0]:
        return "empty-box"
    return "below-floor" if len(visible[0]) < floor else "not-substring"


def pending_payload(frame: str, payload: str) -> str:
    """After Enter only the input box counts. Echoes in the transcript cannot authorize a retry."""
    lines, prompt, tail = _input(frame)
    if prompt is None:
        return "held" if payload and _tail_matches(tail, _squeeze(payload)) else "no-region"
    if _empty_prompt(lines, prompt, payload):
        return "empty-box"
    return _visible_payload(lines[prompt:], payload)


def payload_draw(frame: str, payload: str, *, blind: bool = False) -> str:
    """Enter requires a visible end or collapsed paste. Only a blind send can be retyped."""
    lines, prompt, tail = _input(frame)
    probe = _squeeze(payload)
    if prompt is None:
        return "shown" if _tail_matches(tail, probe) else "wait"
    if not _empty_prompt(lines, prompt, payload):
        box = _squeeze("".join(lines[prompt:]))
        if b"[Pastedtext" in box or (probe and probe[-_MATCH_BYTES:] in box):
            return "shown"
    if not blind:
        return "wait"
    # On the first draw even a transcript echo rules out typing again.
    return "seen" if _visible_payload(lines, payload) == "held" else "retype"


def shows_payload_end(frame: str, payload: str) -> bool:
    return payload_draw(frame, payload) == "shown"


def _tail_matches(tail: list[str], probe: bytes) -> bool:
    # With the prompt offscreen, any text between chips must be from the
    # payload. The last run must be its end. An empty probe asks only about held input.
    box = _squeeze("".join(tail))
    suffix = probe[-_MATCH_BYTES:]
    if not box or not probe:
        return bool(box)
    if box.endswith(suffix):
        return True
    end = 0
    for chip in _CHIP.finditer(box):
        if box[end:chip.start()][-_MATCH_BYTES:] not in probe:
            return False
        end = chip.end()
    return end > 0 and probe.endswith(box[end:])


def _held_box(frame: str) -> tuple[str, bool, bytes]:
    # Column zero only. Quoted prompts on wrapped rows belong to the message.
    lines = frame.splitlines()
    start = next((i for i in reversed(range(len(lines)))
                  if lines[i].startswith(("❯", ">")) or _MORE.match(lines[i])), None)
    if start is None:
        return "", False, b""
    rows = lines[start:]
    tail = bool(_MORE.match(rows[0]))
    region = "\n".join(rows)
    end = next((i for i, row in enumerate(rows[1:], 1) if _RULE.fullmatch(row)), len(rows))
    rows[0] = "" if tail else rows[0][1:]
    return region, tail, _squeeze("".join(rows[:end]))


def held_delivery(frame: str, message_id: str, before: str) -> tuple[str, str | None]:
    """Only a complete, single delivery can authorize an Enter on the same pane."""
    return _match_held(classify(frame), _held_box(frame), message_id, before)


def later_delivery(frame: str, before: str) -> tuple[str, str | None]:
    """Watchdog recheck. Require a visible ID and the same wrapped text, never a paste chip."""
    import hashlib

    held = _held_box(frame)
    box = held[2]
    trailer = re.search("⟦plane:(msg_[0-9a-f]+)⟧$".encode(), box)
    if not trailer:
        return "no-trailer", None
    message_id = trailer[1].decode()
    verdict, match = _match_held(classify(frame), held, message_id, before)
    if match not in ("text", "tail"):
        return verdict, None
    return verdict, message_id + " " + hashlib.sha256(box).hexdigest()[:32]


def _match_held(state, held, message_id, before):
    region, tail, box = held
    if state.busy:
        return "busy", None
    if not region or state.first_use or state.place == "menu" or (not tail and not state.held):
        return "not-held", None
    if "Esc to cancel" in region or "Esc to go back" in region:
        return "not-held", None
    if tail and re.search(r"↓ [0-9].* more", region):
        return "not-shown", None
    if b"[Pastedtext#" in box:
        chip = re.fullmatch(rb"\[Pastedtext(#\d+)(?:\+(\d+)lines?)?\]", box)
        if tail or not chip:
            return "chips", None
        if chip[2] not in (b"1", b"2"):
            return "chip-lines", None
        if before != "empty":
            return "chip-unproven", None
        return "chip", "chip" + chip[1].decode()
    trailer = f"⟦plane:{message_id}⟧".encode()
    if trailer[-_MATCH_BYTES:] not in box:
        return "not-shown", None
    if not box.endswith(trailer):
        return "glued", None
    prefix = box[:-len(trailer)]
    if not tail:
        if not prefix.startswith(b"[Claudlobby"):
            return "glued", None
        prefix = prefix[len(b"[Claudlobby"):]
    if "⟦plane:".encode() in prefix or b"[Claudlobby" in prefix:
        return "glued", None
    if tail:
        return ("tail", "tail") if before == "empty" else ("tail-unproven", None)
    return "text", "text"


def watchdog_veto(frame: str, *, at_rest: bool, extension: str = "") -> str:
    """The first reason to wait, in the order reported by the compaction tick."""
    if extension == "busy" or is_busy(frame):
        return "busy"
    lines, prompt, tail = _input(frame)
    first, _, kind = _prompt_state(lines, prompt)
    if kind == "menu":
        return "menu"
    if kind == "held" or _tail_matches(tail, b""):
        return "held"
    if prompt is not None:
        if extension == "idle" or _IDLE.search(frame):
            return ""
        # A suggestion counts as rest, but never licenses typing /compact.
        # Unlike a new message, a watchdog must leave retry and queue hints alone.
        if at_rest and first.startswith('Try "') and not any(hint in first for hint in (
                "Press up to edit queued messages", "Resend your message to try again", "Send a message to try again")):
            return ""
    return "no_prompt"


def stop_wait(frame: str | None, *, extra_busy: bool = False) -> str | None:
    """Only work or unsent input can delay a stop. An idle menu is safe."""
    if not frame or not frame.strip():
        return "unreadable_screen"
    if re.search(r"^[^\x00-\x7f] +Compacting conversation", frame, re.M):
        return "compaction"
    state = classify(frame)
    if extra_busy or state.busy or re.search(r"^[^\x00-\x7f] +[^ ].*… \((running |[0-9]+[hms])", frame, re.M):
        return "step"
    lines, prompt, _ = _input(frame)
    if prompt is not None and "Press up to edit queued messages" in lines[prompt]:
        return "queued_message"
    if state.held:
        return "unsent_message"
    if prompt is not None and _counts_background(lines[prompt + 1:]):
        return "background_command"
    return None


def _counts_background(rows: list[str]) -> bool:
    # The left arrow counts waiting sessions across the whole login.
    footer = re.sub(r"← [0-9]+ agents?", "", "\n".join(rows), count=1)
    return bool(re.search(r"(?<![0-9])[0-9]+ ((background )?(shell|agent|task|monitor|command)s?"
                          r"|[a-z]+ still running)(?![a-z])", footer))


def _unoccupied_region(frame: str) -> list[str]:
    state = classify(frame)
    lines, prompt, _ = _input(frame)
    if (prompt is None or state.busy or state.held or state.first_use
            or state.place == "menu" or "Press up to edit queued messages" in frame):
        return []
    return lines[prompt:]


def _empty_refusal(region: list[str]) -> bool:
    # A draft can start with a blank line. Require the rule immediately below the prompt.
    return (len(region) > 1 and region[1].lstrip().startswith("─")
            and not _counts_background(region[1:])
            and not re.search(r"· [0-9]+ [a-z]", "\n".join(region)))


def session_idle(frame: str, *, refused_and_ended: bool, extra_idle: bool = False) -> bool:
    """Only a bare prompt or a confirmed, empty sign-in refusal can end a wait."""
    region = _unoccupied_region(frame)
    return bool(region and (extra_idle or _IDLE.search(frame) or (refused_and_ended and _empty_refusal(region))))


if __name__ == "__main__":  # Remaining shell callers supply their existing capture on stdin.
    import sys

    try:
        frame, _, payload = sys.stdin.buffer.read().decode().partition("\0")
    except UnicodeDecodeError:
        sys.exit(2)
    if sys.argv[1:] == ["busy"]:
        sys.exit(0 if is_busy(frame) else 1)
    elif sys.argv[1:] == ["idle"]:
        sys.exit(0 if _IDLE.search(frame) else 1)
    elif len(sys.argv) == 3 and sys.argv[1] in ("compact", "rest"):
        print(watchdog_veto(frame, at_rest=sys.argv[1] == "rest", extension=sys.argv[2]))
    elif sys.argv[1:] == ["prompt"]:
        lines, prompt, _ = _input(frame)
        print(_prompt_state(lines, prompt)[2])
    elif sys.argv[1:] == ["pending"]:
        print(pending_payload(frame, payload))
    elif sys.argv[1:] == ["region"]:
        lines, prompt, _ = _input(frame)
        if prompt is not None:
            sys.stdout.buffer.write(("\n".join(lines[prompt:]) + "\n").encode())
    elif sys.argv[1:] in (["draw"], ["blind"]):
        print(payload_draw(frame, payload, blind=sys.argv[1] == "blind"))
    elif sys.argv[1:] == ["input"]:
        state = classify(frame)
        kind = "held" if state.held else "menu" if state.place == "menu" else "empty"
        waiting = state.place == "menu" and _numbered_menu(frame)
        print(kind + (" waiting" if waiting else ""))
    elif sys.argv[1:] == ["refused"]:
        sys.exit(0 if _empty_refusal(_unoccupied_region(frame)) else 1)
    elif len(sys.argv) == 3 and sys.argv[1] == "later-match":
        verdict, proof = later_delivery(frame, sys.argv[2])
        print(verdict if proof is None else f"{verdict} {proof}")
        sys.exit(1 if proof is None else 0)
    else:
        sys.exit(2)
