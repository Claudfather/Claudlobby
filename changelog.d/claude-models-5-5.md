### Added — Sonnet 5.5 is a known name, and a Fable 5.2 bot on auto is no longer asked to autocompact (#4260)

A bot that pins `claude-sonnet-5-5` no longer gets a `model-unknown` warning. With
`auto_compact_window: auto`, a `claude-fable-5-2` bot's settings now name it `"auto"`, so the
offer to autocompact earlier cannot stall it. Claude Code runs Fable 5.2 from version 2.1.321.
