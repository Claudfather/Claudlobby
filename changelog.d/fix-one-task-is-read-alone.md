### Fixed — one task is read alone, not with every task of its fleet

`task show`, `assignment show` and every command that changes a task or an assignment read all tasks of the fleet with
their whole history, some of them more than once, to find the one they were asked for. They now read that task alone.
A shortened ID, an ID that is not found, and a task whose events name another task's assignment still take the fleet's
read. Answers, refusals and hints stay the same.
