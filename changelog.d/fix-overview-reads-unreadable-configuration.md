### Fixed — the overview reads say that the current configuration cannot be read

`claudlobby context show`, `fleet show`, `bot show`, `bot capabilities`, `project list` and `project show` answered `internal error; see <ID>` where a managed installation's current configuration could not be read. They now say `current configuration cannot be read; see claudlobby host update status`, with exit code 4 and, in `--json`, the code `conflict`.
