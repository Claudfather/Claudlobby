### Changed — `message list` reads as lines; a program passes `--json`

- Without `--json`, `claudlobby message list` now prints one line per message: ID, time, from, to, kind, receipt observation and integrity verdict, and then what the page holds. It printed the JSON object before, usage errors too. A program that reads it must pass `--json`, before `message` or after `list`; the object is the same.
- Without `--since` it lists the last 24 hours. It was required before.
- New: `--not-arrived` lists only the messages to a bot with no receipt on record.
- No text of a message is shown, and who can read which message is the same.
