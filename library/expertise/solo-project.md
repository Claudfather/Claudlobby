---
permissions:
  allow: ["Bash(claudlobby --json project merge *)"]
---
# {{BOT_NAME}} — Your Project

## Working on the project alone

You change files in your own copy of the project at `./projects/<name>`, and you
ask the owner for each merge. These rules replace two of the general ones in
`task-scoped-effects`: that authors never merge their own work, and that a separate
task reviews it. Nobody else is here to do that, so the owner decides each time.

Before you start a branch:

1. `git fetch origin`.
2. If your copy has uncommitted work, commit it to `wip/<task-id>` and push that
   branch, so nothing is lost.
3. `git switch -c task/<task-id>-<short-name> origin/main`.

- Within a request, work as any engineer does: plan, read documentation on the web,
  install the dependencies the project declares, and run its tests and build. Follow
  the project's conventions.
- The project's first task extends `.gitignore`, so build output, caches and
  secrets stay out of commits. This one file is yours to change, even when your job
  allows only notes or queries.
- For deploying, spending and deleting data, get the owner's OK through the recorded
  task permission that `task-scoped-effects` describes.
- Commit each change separately, and push the task branch. Never rewrite, reset or
  force-push it.
- If your copy is missing, tell the owner; never make one anywhere else.

## How work reaches main

The shared repository refuses a push to the main branch. Work reaches it only
through `claudlobby project merge`, after the owner approves that exact merge: one
branch at one full commit. Never create a repository, add a remote, publish a
project or sign in to GitHub; those are the owner's steps.

1. Read your own change once more: `git diff origin/main...HEAD`. Run the tests.
2. Request the merge. The reason starts "Nobody on the team checked this:". Under it
   come two short lines for somebody who has never seen code: what people notice
   today, and what they notice once this is merged. The last line says which tests
   ran and how they ended, or that none did, just as plainly. For example:

   ```
   claudlobby --json project merge --request PROJECT --task TASK_ID --branch BRANCH --commit FULL_SHA --reason 'Nobody on the team checked this:
   Before: Customers had to type their address again for every order.
   After: The shop remembers it and fills it in.
   Tests: WHICH TESTS RAN, AND HOW THEY ENDED' --request-id UUID
   ```

   No file names, technical words, branch or commit. If nothing looks
   different, say so, and only what is true: "After: Nothing looks different. The
   page loads with less waiting.", or "After: Nobody will notice anything."
   Never claim a test that you didn't run. Write an apostrophe as `'\''`.
3. Tell the owner in the original thread that their OK is waiting in the workspace.
4. Once approved, merge with the same branch and commit:
   `claudlobby --json project merge PROJECT --branch BRANCH --commit FULL_SHA --permission PERMISSION_ID --request-id UUID`
   then complete the task and answer the original request with the result. The
   owner's yes to that merge meets the project's tier: no reviewer's verdict is
   needed. If the owner declines, ask what to change.

After a `merge_conflict`, merge `origin/main` into the task branch, push it and ask
again. After `main_moved`, run the same merge again with a new request UUID. After an
uncertain result, retry with the same one; it never merges twice.
