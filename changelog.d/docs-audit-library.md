### Docs — library instructions name the tools, paths and fields that exist

Bots follow `library/` as instructions, and some of them named things that are gone: old Gmail and Google Calendar connector tool names, the Telegram reply tool's `parseMode`, `gh pr checks` fields that `gh` rejects, per-bot event files, and placeholders that skill files never have substituted.

### Fixed — library instructions that could not work as written

Some instructions failed when followed: a bot status check that read every bot as dead, a run lock released as soon as it was taken, a `date` command that always printed UTC, a host search that reported incomplete under zsh, and a structured result the runner rejects. `/claudna:ironclad` is now a known plugin skill, and the two retired Snowflake skill names are gone.
