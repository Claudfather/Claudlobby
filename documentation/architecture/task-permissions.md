# Task permission decisions

Claudlobby owns permission requests and their decisions. A message, escalation,
feedback comment or passing review does not grant permission. The website must
use this owner through an independently authorized host action adapter.

`task permission request TASK_ID --scope-file FILE --reason TEXT --request-id UUID`
records a request from the generated task worker or fleet manager. The scope
file has exactly three fields:

```json
{
  "action": "merge",
  "target": "https://github.com/example/app/pull/12",
  "constraints": "Only head aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa; squash after required review and CI pass."
}
```

Actions are `merge`, `deploy`, `spend` and `delete`. The target and constraints
describe the exact proposed effect: include the revision, environment, budget
ceiling or deletion selection that the human needs to assess. Never include
credentials. These fields and the reason are retained in the host's Plane.
The scope digest covers all three fields; it is not a bearer credential.

`task permission list` lists the requests still waiting for a decision in the selected fleet (permission id, kind, who asked, task and its title, target; `--json` adds when it was asked and, for a merge, its project and branch). A request whose task has ended or gone to another assignment can only be declined: it comes after all the others and says so (`"open": false` in `--json`), and the workspace's list leaves it out. When some requests could not be read, it says that more may be waiting than are listed (`unread` in `--json`). It reads the same records as the workspace's request list and, like `show`, may be run by a bot or an operator; it has no expiry column because requests do not expire. `task permission show PERMISSION_ID` reads the original scope, requester, task,
assignment and latest decision.

A person answers at the computer's own terminal:

```bash
claudlobby --fleet TEAM task permission approve
```

or `decline`. With one request waiting it shows that one, with several it lists
them and asks which. It shows who asks, the task's title (its start, when it is
very long), and in full the reason, every limit, the target and the action, with
the last two right above the question. Each line that a team wrote starts with
`>`. Characters that draw nothing are written out, and so are the line breaks of
a target and of any text of more than 20 lines. When a letter may not be the one
it looks like, the text is there a second time in plain letters. A request with
more lines than the window says so. Only the typed word (`APPROVE` or `DECLINE`)
decides, and the decision holds for exactly what was shown: a request that
changed meanwhile is refused. Before it records the answer it prints the
complete command, which gives the same answer again if the result was lost and
never a second one. Without `--reason TEXT` it records "Decided at the terminal
on this computer." An identifier or a digest that is given has to match.

The complete form is `task permission approve|decline|revoke PERMISSION_ID
--scope-sha256 DIGEST --reason TEXT --request-id UUID`. `revoke` always takes it,
and so does every call with `--json` or without a terminal. It previews the
complete record as JSON and
requires confirmation through the operator terminal. Generated bot and timer
contexts cannot use this door: it refuses their selectors and, on an activated
host, refuses before the terminal opens when the process runs inside a managed
unit. Composed bot permissions also deny the three decision forms. The actor
comes from the resolved local account, never a supplied `--by` claim. The
terminal is an accident boundary, not a sandbox against other processes with
the operator's OS privileges.

The request is bound to one host, fleet, bot and task assignment. Approval is
valid only while that task remains open, the assignment is unchanged, and the
requester remains its declared manager or assignee. A changed assignment needs
a new request. Decline and revocation remain available for stale work. An
already decided request cannot be approved again; revocation does not restore
it to pending. A repeated request UUID returns the retained outcome, and an
altered payload with that UUID conflicts. A lost response must be inspected or
retried with the original UUID. No command automatically resends a notification.

`task permission check PERMISSION_ID --scope-file FILE` checks the current bot
and exact scope. It executes nothing. An approved scope remains a standing
authorization for those exact terms until revoked or made stale by task state;
this is not a single-use execution ticket. Callers still need the operation's
own idempotency, review, credentials and result reconciliation. Checking a
permission never proves that a merge, deployment, purchase or deletion happened.

The internal `require_permission` function is the common policy read for action
adapters. An adapter must construct the scope from its actual operation inputs,
check it at admission, and enforce the stated constraints. A user-supplied
scope digest alone is not sufficient. Revocation stops subsequent admission;
it cannot undo an effect already admitted. Arbitrary shell commands are not
intercepted by this module. Specific effect adapters must enforce the scope
before claiming the complete execution flow.

Requests and decisions use existing immutable Plane system events, request
receipts and task locks. There is no new website permission database. Incomplete,
truncated or inconsistent history refuses authorization rather than being
interpreted as permission. Every permission fact must match the exact projection
in a receipt from the canonical command. Generic `plane emit` data cannot grant
permission by claiming a human subject or a reserved-looking emitter name.
Conflicting or unprovable records make that request unusable; they never reopen
an older approval after a missing revocation.

Ordinary restarts preserve both the Plane and its request receipts. The existing
database-only replacement-host backup preserves event history but excludes these
receipt files along with other local authority. Restored event rows alone cannot
authorize work: make a fresh request and obtain a new operator decision. Restoring
the database also does not restore host login credentials or browser grants.

## Merging into a local git project

`claudlobby project merge` is the one door to a local git project's `main`
(`fleet.yaml` `projects`, a shared bare repository on this computer outside the
data root). It is an effect adapter for this owner: it writes the scope itself
and checks it immediately before the merge. Only the fleet's manager (the
team's lead) may request or make a merge (`not_the_lead`), even while another
bot holds the task's assignment.

`claudlobby --json project merge --request PROJECT --task TASK_ID --branch B --commit SHA --reason TEXT --request-id UUID`
needs a full commit id that is the tip of `B` in the shared repository. It
saves the scope, reason and task under the bot's `data/permission-requests/`
and records a request through `task permission request`, with this scope:

```json
{
  "action": "merge",
  "target": "<project>: branch <B> at <SHA>",
  "constraints": "into main on this computer; history kept"
}
```

`claudlobby --json project merge PROJECT --branch B --commit SHA --permission PERMISSION_ID --request-id UUID`
rebuilds the same scope and runs the same check as `task permission check`:
a pending, declined, revoked or stale permission, or another bot's, refuses
with no change. It then fast-forwards `main` to the commit when it can, and
otherwise writes a merge commit with both parents. `main` moves by
compare-and-swap, so a conflict (`merge_conflict`) or a `main` another merge
moved first (`main_moved`) changes nothing. It never force-pushes, never
rewrites history and never merges into anything but `main`. It records
`project_merged` (task, permission, branch, commit, `main` before and after,
the commit's subject) under its request receipt. A retry with the same UUID
after a lost response reports the merge instead of merging twice; it records an
earlier update only for this exact branch, commit and approved permission, and
only while `main` still holds it (`not_merged` otherwise).

### Merging after another bot's check

The owner can let a team merge into its own local projects without being asked for
each merge. That is off until they do, on a card of the workspace on Linux or with
`host owner allow-checked-merges --target-fleet F --actor human:ALIAS`, and off again
with `host owner revoke-checked-merges --fleet-uid FLEET_UID`. The grant is the
team's, covers its local projects now and later, and ends with the owner's pairing.
Merges already made stay. The lead then runs

`claudlobby --json project merge PROJECT --checked --task TASK_ID --branch B --commit SHA --request-id UUID`

It needs no permission record and merges only when all of this holds, against one
reading of `main`:

| What has to hold | Otherwise |
|---|---|
| The project is kept on this computer only, and the caller is the lead | `unsupported_origin`, `not_the_lead`, `not_a_shared_repository`, `github_copy` |
| The task is open, was admitted for this project and is with the lead | `task_closed`, `other_project`, `task_not_held` |
| The commit has everything `main` has, and is the branch's tip | `behind_main`, `branch_moved` |
| The owner has agreed to every merge they were asked about for this task, or for a commit this one would bring | `owner_decides` |
| Another bot that checks this team's work (its role is `reviewer`, or it is called that and has no role) was given the task, and every one that was opens its newest report with `APPROVE` and this full commit. No other bot's newest verdict on the task is `CHANGES` | `not_checked`, `not_approved`, `checker_left` |
| Each commit it would bring is, by author and committer, one of the team's bots and none that checked it | `other_author` |
| It changes nothing the bots are told or run by, nor the usual files for checking a project or putting it online | `steering_files` |
| The owner's grant is on | `not_allowed` |

A refusal changes nothing, and says when the lead should ask with `--request`. `main`
only moves forward to the checked commit, never to a merge commit, and not at all when
another merge was first (`main_moved`). It records `project_merged` with `checked_by`
in place of a permission. A merge that was cut off before its record is recorded once
by the next try, under any request; a commit `main` already holds is
`already_merged`, a logged merge that `main` lost is `not_merged`, and a commit the shared
repository doesn't have is `commit_missing`.
A bot that has [left the team](front-end-contract.md#a-bot-leaves-a-team) can't stand for a merge: its `APPROVE` no longer
counts, a commit of its own is `other_author`, and so the owner is asked. Its `CHANGES` still stands in the way, as
`checker_left`, since it can't look again. An approval that was taken back with it counts as one the owner hasn't given. When the only
bot that checks leaves, the grant stays on and every merge is asked for, until another one joins.
On a computer that records task facts without their words no verdict can be read, so
`--checked` never merges there and the lead uses `--request`. It catches mistakes, not a bot that sets out to cheat, since the
bots on a computer share one account. A project that goes online by itself after a
merge does so after these too; the grant covers no other deploying, spending or
deleting.

A new shared repository refuses every push to `main`, non-fast-forward pushes
and branch deletions, and keeps a reflog of every update; setup sets these again
when it reuses an untouched one. Bots share one operating-system account, so
these are accident guards, not a security boundary. The same holds for each
bot's deny rules: no bot may edit the shared repository, name it in a shell
command, or run the git commands that move `main` or turn off its push guard,
and only the lead may run `project merge`. A GitHub origin is not
merged by this command yet.

## Where a permission is answered

A permission is answered with `task permission` on the computer, or on the website
through a run the person confirms ([the front-end contract](front-end-contract.md)).
The website's connections, over HTTPS and over SSH, carry no permission decision:
their action routes refuse the `permission` kind.

`host owner allow-permissions --target-fleet F --actor human:ALIAS` and
`host owner revoke-permissions --fleet-uid FLEET_UID` keep a separate local grant that
read, message, nudge, feedback and workspace grants never imply. No connection uses
that grant yet, and revoking it leaves recorded approvals in place: revoke each with
`task permission revoke`. Normal task closure or reassignment also ends their use.

After the first recorded decision, a notice goes to the original requesting bot
through canonical messaging. The decision UUID determines a separate durable message
request. Delivery is reported separately as `received`, `unknown`, or `failed`. Only
matching receiver byte evidence confirms receipt. An unreachable bot does not undo
the decision. Repeating the command never resends the notice; the website's run,
repeated after a lost answer, sends the same durable request again when the notice
has not been received. The notice names the record; it is not an execution ticket.
No approved effect is executed. All records remain on the host.

A confirmed approval can still be revoked while its earlier notice is
unconfirmed.
