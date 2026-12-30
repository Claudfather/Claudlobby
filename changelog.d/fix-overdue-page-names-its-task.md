### Fixed — an overdue assignment's event names the assignment and its task (#2115)

For an assignment made with `task assign`, the `overdue_dispatch` event carried `"task_id":"-"` and no assignment, and the page to the manager named no task. Both now name the two: the event has the new field `assignment_id`, and `task_id` is the task's own ID (`wi_…`). A row of the retired dispatch log keeps its legacy id.
