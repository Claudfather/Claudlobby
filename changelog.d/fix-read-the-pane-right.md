### Fixed — a pane reads the same with and without a UTF-8 locale (#2072)

The idle pattern held the prompt glyph in a bracket. Without a UTF-8 locale grep reads that bracket byte by byte, and one of its bytes also starts the last character of every box border, so a frame with a queued message, a question or the usage-limit menu read as idle. The glyph now stands in an alternation, as in the other pane patterns.

### Fixed — keepalive knows the wait option of the menu at a monthly spend limit (#2339)

There the option that only waits is called "Wait for limit to reset". `usage-limit.py` now takes it as well as "Stop and wait for limit to reset". Each label must match word for word, and no other row is ever chosen.
