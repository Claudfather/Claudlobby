"""Text people and bots wrote, on a terminal: nothing in it may act on the screen or turn its direction."""

import json
import re

#: Control characters, line and paragraph separators, and the characters that turn a text's direction.
ACTS_ON_SCREEN = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")


def visible(text: str | None) -> str:
    """``text`` on one line, with each of those characters written out (``\\n``, ``\\u001b``)."""
    return ACTS_ON_SCREEN.sub(lambda found: json.dumps(found[0])[1:-1] if found[0] < "\x7f"
                              else f"\\u{ord(found[0]):04x}", text or "")
