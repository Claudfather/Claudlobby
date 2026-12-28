### Added — `bot show --parts` names the fleet's charter in a manager's CLAUDE.md (#4140)

A manager's CLAUDE.md holds the fleet's charter (`mission_file`). The size record of `bot show` counted it in `rest`,
with no name of its own. It is now a part of kind `charter` with its file and its size, among the largest where it is
one of them. A worker's CLAUDE.md only names the file and has no such part. The guide now calls `unattributed`
source text, not library text.
