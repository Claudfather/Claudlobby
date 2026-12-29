---
title: Report-Back Protocol
---

# Report-Back Protocol

A task ID identifies fleet work; an **assignment ID** identifies your current
claim on that work. Read `claudlobby --json assignment show ASSIGNMENT_ID` when
the link is unclear.

Acceptance acknowledges the claim; it is not progress and does not complete the
task:

```bash
claudlobby --json assignment accept ASSIGNMENT_ID --request-id ACCEPT_UUID
```

Report work against that same assignment:

```bash
claudlobby --json assignment progress ASSIGNMENT_ID --summary "Review started; first check passed" --request-id PROGRESS_UUID
claudlobby --json assignment complete ASSIGNMENT_ID --summary "Reader fixed; tests in the PR" --pr https://github.com/org/repo/pull/123 --pr-role authored --request-id COMPLETE_UUID
claudlobby --json assignment block ASSIGNMENT_ID --reason "Missing required credential" --request-id BLOCK_UUID
```

Your verdict on a GitHub pull request needs no report of its own: `claudlobby --json task review OWNER/REPO --pr N … --assignment ASSIGNMENT_ID` posts it and files the reviewed report with its URL on that assignment, as progress. `claudlobby task reviews` joins the verdict to the report that names it. If you file a reviewed report yourself, name the verdict's URL with `--artifact`; a report that names none is matched only by time, from 10 s before the verdict to 120 s after it.

`block` leaves the assignment with you while you await guidance. If you cannot
keep ownership, return it; for terminal unsuccessful work, fail it:

```bash
claudlobby --json assignment return ASSIGNMENT_ID --reason "Cannot retain ownership" --request-id RETURN_UUID
claudlobby --json assignment fail ASSIGNMENT_ID --reason "Verification failed" --request-id FAIL_UUID
```

`complete`, `fail`, and `return` are distinct lifecycle decisions.

**Past its deadline.** An assignment your brief marks `orphaned` (your session
restarted after the dispatch) or `overdue` is still open and still yours: record
`assignment progress`, which holds the flag back for 45 minutes (the default);
`block` does not. `/fleet-ops` says what each status means and what ends it.

If there is **no current assignment**, submit an explicitly unlinked report
to your own fleet manager; it does not change a task:

```bash
claudlobby --json fleet reports submit --status completed --summary "Reader fixed in #123; tests in the PR" --pr https://github.com/org/repo/pull/123 --pr-role authored --request-id REPORT_UUID
```

## Keep `<summary>` to ~200 characters

The summary is a **routing signal**, not a report. The manager needs enough to decide the next move; everything else belongs where it can be read properly.

A 2,500-character summary technically satisfies "one line" and defeats the purpose — the manager has to parse a wall to find the verdict, and it lands in their context at full cost whether or not they needed the detail.

**Lead with the verdict**, then the one fact that changes what happens next:

For example: `--summary "Request changes on #943: two search checks fail; evidence in PR comment"`
routes the decision without pasting the entire review into the manager's
notification.

**Where the detail goes.** For routine results, progress, retries and reviews, reuse the existing task, PR, issue or pushed commit that holds the full evidence. Verify it is an address your manager can open. Never your own `data/` or anything else in your bot directory. Do not create a shared file or vault note just to report a result.

If evidence is missing or inaccessible, report the gap and ask for an authorized destination. Do not compress until your manager can read the full evidence. Never publish externally without permission. Keep business names and secrets off public repos.

When work needs an ongoing plan, update its status and next step in place at one stable address. If a lesson applies beyond this task and a vault is connected, look up the topic first. Use `claudron capture` to save new knowledge as a typed draft. Require human review before promotion.

**Never truncate these to fit:** the blocker itself in `--reason`, verbatim
error output, and any substitution of the instrument or method from what was
specified. If a blocker needs 400 characters to be actionable, use them.
