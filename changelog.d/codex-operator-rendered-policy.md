### Added — Compare rendered bot instructions and settings internally (#3444)

The private trial detects changes to the contents or modes of each bot's
`CLAUDE.md` and `.claude/settings.local.json`. Incomplete evidence stays
unknown. Matching files alone cannot authorize a configuration update.
