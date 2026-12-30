### Fixed — the compaction guard reads the messages of its own time, not every one on record

While a compaction request waits, keepalive asks once a minute whether an assignment was delivered to the bot since the
request. That read went through every message on record. It now reads the messages to the bot's fleet that landed since a
day before the request. What counts as a delivery stays the same.
