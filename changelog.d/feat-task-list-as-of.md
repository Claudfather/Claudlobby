### Added — which tasks were open at a past moment (#3465)

`claudlobby --json task list --as-of TIME` lists the tasks as they stood then: the state, assignee, deadline and
workstream of that moment, with the same IDs, filters and paging as `task list`. It answers from this computer's record,
from the record's start on, and says when that is (`record_starts`); an earlier time or a future one is refused. It does
not say how far an assignment's instructions got.
