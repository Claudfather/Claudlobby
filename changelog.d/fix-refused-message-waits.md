### Fixed — a message that a bot's input box does not take waits and goes in by itself (#2842)

When the input box of a bot held text, when a menu was open or when a compaction took longer than a minute, `message send`, `message reply` and `assignment deliver` typed nothing and ended with an error. The bot never learned of the message, and it got there only when its sender ran the same command again. Now such a message waits, and the framework types it once, as soon as the box is empty, also while the bot works. For a box that holds text, every send first tries again for five seconds.

The answer reads `delivery=held` with `held_for=box`, names what was in the way, and the exit is 0. A script that read the exit alone as "sent" should read `delivery`. The same command with the same request UUID says how the message stands and types nothing. A later message of the same sender to the same bot goes in behind it. When the message does not go in within 120 minutes, its sender gets a message that says why.

A stopped bot, a missing session and one of Claude's first-use screens are still an error at once, and so is a refused message that nothing could deliver later. A person's message and a report to the lead do not wait: a refused one still ends with an error.
