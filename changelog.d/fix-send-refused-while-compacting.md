### Fixed — a send that a bot can run again types nothing into a bot that is still compacting (#3041)

A send waits up to 60 s for its recipient's compaction to end, and then typed its text anyway. The text could stay in
the input box long after the compaction, and every other message to that bot was refused meanwhile. A send that a bot
can run again with `--retry-uncertain` (`message send` and `reply`, `fleet reports submit`, `assignment deliver` and
the linked reports) is now refused, and its answer says when to run it again. Once the compaction is over, a report's
second run goes in like a first send, also into a busy pane. What nobody runs again, such as a person's message or a
nudge, still goes in. A message that is kept while an update restarts its recipient still arrives once when its sender
runs it again: the second run answers `held`, as the first one did, and sends nothing.
