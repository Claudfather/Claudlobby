### Added — `host doctor` says which Claude Code version bots start and how the last update went (#1639)

A "This computer" line names the version a start runs, other installs on the same PATH and how the last
daily update ended. It warns when bots start an older install than one beside it that the daily update
has already run past, or with that update off, and when the update failed. It fails when the program bots
start does not run. Each fleet gets a line about running bots still on another version. `--json` carries
the same under `claude_code`, `host_checks` and `claude_code_bots`. The daily update now records how each
run ended in `state/claude-update.json`.
