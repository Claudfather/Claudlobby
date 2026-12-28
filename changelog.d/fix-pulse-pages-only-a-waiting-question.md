### Fixed — the pulse pages only for a question that still waits

The pulse sends "NEEDS YOU" for a question a manager raised on a task. It read every raise on an open task, so a question answered or withdrawn before the next pulse was still sent to a person. It now asks the same rule as the inbox and sends only for a question that still waits. One whose end can't be read is still sent, and a question already sent is not sent again. `plane-lookup.py --escalated` prints one more column, before the question: `1` while it waits, `0` once it has ended (#4155).
