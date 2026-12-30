### Fixed — the first message to a new bot no longer reports an error although it arrived

A send waits up to 10 seconds for proof that the bot received its message. For a bot that had never confirmed one, it
gave up at the first look, so its first message, or its first task, ended as `delivery_unknown` with "final receiver
proof is incomplete". It now looks until the wait is over, and so does `message receipt --wait`. Nudges, reports
and recheck messages do the same. A bot whose receipt hook doesn't work therefore takes the full wait before the same
error.

### Fixed — the overview says "can't tell" for the lost dispatches of a bot whose folder can't be opened

An overdue dispatch of such a bot was left out of `orphaned`, which still read as a complete count. `orphaned` is now
null, and `orphaned_reason` names the bot.
