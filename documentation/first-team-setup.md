# First-team setup

The package's `revenue-web-app` template creates a lead, engineer and reviewer for a human-approved goal in an existing repository. No Telegram channel is required. This page describes the operator CLI route; newcomer browser setup on the managed Git runtime has not completed cold-host acceptance. Do not substitute the old browser launch or guided installer for these commands.

Complete [Getting started](getting-started.md) through managed installation preparation and its credential gate. Keep the stable `CLI`, explicit `DATA`, and the native installation directory from its first step. Provider sign-in, Git/CLI and MCP repository access must be verified for this OS user; a repository name or website login proves none of those. The README lists [what leaves your computer](../README.md#what-leaves-your-computer).

## Prepare one exact team

Use the exact approved repository and a bounded goal, replacing the example values. This stages the same retained update operation used by authored `--config` setup. Choose this command or the authored-config command, not both.

```bash
"$CLI" --root "$DATA" --fleet example fleet setup \
  --template revenue-web-app --repository example-org/example-repo \
  --goal "Implement the approved issue with review and the repository's required checks" \
  --install-directory "$NATIVE_DIRECTORY" --plan-only --json
```

Review the original request ID, target revision, configuration fingerprint, team, repository, goal and native consumers; [getting started](getting-started.md#2-prepare-the-first-fleet) has a command that shows the first three and every service and job, without the rest of the long plan. Preparation starts no agents and grants no owner/browser access. Stop before continuing until credentials, repository access and the exact native scope are approved. Starting agents can consume provider usage.

GitHub MCP uses the shipped `github` fragment and its credential contract: put `GITHUB_PAT` in the team's private `.env` file, `$DATA/local/<fleet>/.env`, here `$DATA/local/example/.env`, as the line `export GITHUB_PAT='VALUE'` (create the folder if needed, and `chmod 600` the file, so it is for your user only), before the team starts, never in Git or a command argument. [GitHub](integrations.md#github) gives the token's steps and scopes. Once the team is set up, `"$CLI" --root "$DATA" --fleet example connector keys set GITHUB_PAT` changes it ([Replace a key](runbooks/replace-a-key.md)).

```bash
"$CLI" --root "$DATA" host update status --json
"$CLI" --root "$DATA" host update continue --json
```

If a response is lost, inspect and continue the original operation. Do not rerun fleet setup, invent replacement identifiers, or resend an unknown action. Separately observe `host doctor`, `fleet status` and a bounded reviewed task; a committed configuration or launch receipt is not proof of useful work or restart durability.

## Starting a computer with no team

A paired computer whose workspace is linked can also be started with no team. The start is one first install that names no team files. It lays down the computer's own database, recorder, view and scheduled host jobs, and the owner service when this host's settings turn it on. The committed configuration holds an empty team table. No agent starts and no Claude program is installed: the daily `claude-update` job does nothing until a team exists. The start's approval lists, before anything is written, the database, the native directory and whether the start creates it, each service and job it installs, the updater's own job unit, the programs it installs, and the path and hash of this computer's settings file. A declined start leaves the computer as it was. A native directory that does not exist yet, as on a new account, is created only after approval. A start is refused before its approval when the native directory is not one of this computer's or is not a real directory, when an update is already recorded, or when today's guided setup has state on this computer. It is refused after approval, with nothing started, when another update is running, the pairing or workspace changed, or the settings file changed while the approval waited. There is no terminal command for it yet. A start that stops is read with `host update status` and continued with `host update continue`, like any other update. This follows the workspace-first setup flow approved on 2026-11-21. Today's guided first-team setup still refuses a computer it did not start.

## The computer run

The hidden typed run `host owner setup --stdio-computer` (prelude mode `computer`) is the way a client adds a computer and starts it with no team. It asks the folders card, the access list and pairing, one storage card (`initialize_link_storage`) and the workspace link, each only when an earlier run has not, then the start card, dispatches the start, answers `computer_starting` and exits; its exit is what lets the updater proceed. After a declined card the next run asks the cards that remain. After the hand-off a run asks nothing: `computer_ready` once the computer is started and, on Linux, its lasting service answers; `computer_starting` while the start is under way; `start_failed` with core's line when it stopped; `service_silent` when it is started and that service doesn't answer; `workspace_link_differs` when the computer keeps another workspace link or one that ended, and that link stays. It never continues a start: a stopped start is continued by its request id with `host update continue`. A computer where today's guide retains a first-team approval or a Launch, or one in any other state, answers `use_full_guide`; a computer part-way through today's cards with nothing retained is taken over by this run. Today's guide is unchanged. A computer updated after its start is admitted at the later revision only when the run names the finished update record that moved it there; the preparation receipt keeps its first revision and is never rewritten. Only with its link intent (`link_claude: true`) does the run ask anything on a started Linux computer: Claude's install when it is missing, then one card allowing Claude sign-ins for a short time, and it answers `link_ready`. Its refusals are decided before the first card, except the sign-in scope's, which can only be read once Claude is installed, and the approval writer's own checks after the yes; an ending that leaves Claude newly installed and nothing approved is prefixed `installed_` ([the website boundary](architecture/website-boundary.md#the-computer-runs-link-intent)).

## A first team on a started computer

The computer run's folders card makes `~/claudfather-projects` and no `first-team` folder; today's typed guide keeps its own `local-project` team and folder (`guide_team_source()`).

A computer started with no team gets its first team from a team start, once Claude is linked there. It has two steps, `plan_team` and `start_team` (`claudlobby/plane/team_start.py`), which the computer run's team intent asks for (below). Both pass the computer's operator gate first. They refuse, in this order: a computer not started (`not_started`), Claude not linked (`not_linked`), a team already added (`team_exists`), an update in the way (`busy`), a computer today's guide set up (`use_full_guide`), and an owner or workspace link no longer active (`setup_denied`). The plan then refuses a goal the team file cannot carry as one paragraph (`goal_format`: white space at either end, or a control character, line breaks included; and, for a goal from the team run, a line or paragraph separator, a format, private-use or unassigned character, with the zero-width joiner allowed so emoji sequences stay whole).

- **The plan.** `plan_team` composes the team `first_team_source()` names (the `project-team` template) for the person's goal, or with no goal, over a new git project. The goal becomes the team's mission, in the person's own words; the working rules are in the library, never in a mission. With no goal the team file has no mission, and the lead's startup prompt adds one instruction: greet the person once and ask what the team should work on, with `claudlobby --json message open` (below), a rule only that lead is allowed. Core picks its name: the first free of `first-project`, `first-project-2` and so on. A name is free when `~/claudfather-projects/<name>.git` does not exist or is exactly a fresh starter project, one an earlier start that stopped left. No name is asked for. It keeps, in one plan row: the exact team-file bytes and every input they were made from (the goal, the project's name and repository, the installed revision, the committed configuration, the host settings file). The row lasts `PLAN_SECONDS`. It composes the card from those same bytes, so the card shows the goal word for word, the bots, what they can do and ask first, and the project's repository, written `~/claudfather-projects/<name>.git`. A plan writes nothing under `local/` and records no update. A plan never started leaves only its row, which the next plan replaces; the team run clears its own plan when its card gets no yes.
- **The start.** After the card's yes, `start_team` checks that the kept plan is unexpired and its inputs unchanged, and that the computer still has the owner and the workspace link the card was shown under (`preview_lapsed` otherwise, and pressing Start team again shows a fresh card; `setup_denied` when no owner or link is active any more). It checks the owner and the link once more in the write that stores the start's row, and right before dispatch. It then runs the updater's addition ([fleet update lifecycle](fleet-update-lifecycle.md)):
  1. the update record first;
  2. the start's own row, keyed on that record's request id;
  3. the team file;
  4. a render checked against the plan;
  5. the project's repository (made, or reused while it is still fresh, with each git command held to a short timeout);
  6. dispatch.

  A project name taken since the plan, or a start given another name than the plan's, refuses `preview_lapsed`. A computer whose git or folder fails refuses `project_unavailable`: nothing started, and pressing Start team again tries again. The start answers at once and never waits for the updater. A start that stops before dispatch is cleared by the next entry, and its row reads cleared.
- **The finish.** The computer's own finish turns on messages for that one team under the card's name (numbered if taken), in the same write answers to its bots' questions when the start's own card said so (`answers`: only a person's own team, and only when the page asked), and sends the card's goal to its lead once; a start with no goal sends nothing, and its goal reads `none`. It applies only what the card showed, and each part once: the name, the permission and the goal.
  - **It takes two passes, never two at the same time.** The first only turns on messages, with answers where the card said so. The computer starts it once the addition's record says that the team's lead is up and has its own first prompt in (`lead_ready`), while the other bots may still be starting. That pass reads the record itself for the proof that this addition started the lead and saw it ready. The second is the finish as it was: it runs once the addition is healthy DONE, finds messages on, and sends the goal.
  - **Where the first pass doesn't run, or is refused, the finish at healthy DONE does all of it, as before.** That is so when the lead was not seen ready, when another bot or a service had failed by then, and when the first pass's own checks refuse. A first pass that does not turn messages on records no outcome, whatever its reason: it leaves at most the name it chose for the person, as a finish that was cut off does, and the finish at healthy DONE decides. A computer that can't start the finish by itself has no first pass: the page's finish does all of it there.
  - **So the person can write while the start still reads `launching`,** and a start that fails later, because another bot did not come up or the update was cut off, reads `failed` with messages on. Nothing takes the permission back then: the team is there, and its lead was seen up.
  - Each pass holds the finish's lock, and re-checks the owner and the workspace binding the card was approved under. The computer ends the first pass before it starts the second.
- **The lead's opening.** `claudlobby --json message open --text TEXT [--wait SECONDS]` is a team lead's one opening message to the person its team's start let in. It takes text only, one paragraph of at most 500 code points under the goal's character rules (`opening_format` otherwise); there is no `--file`, and the lead's tool rule allows only the `--text` form. Only the generated manager of its own team runs it, with its own `BOT_DIR` and `FLEET_ROOT` present (a provenance check, not authentication), and only when the team's newest start here carried no goal and its finish let a person message the team (`not_a_goalless_start` otherwise, at once; a bot that leads the team only since then gets the same answer). Core reads the recipient from that start's finish and the current message grant: the bot never names it, and `message send` to a person stays refused. It is recorded in the team's chat as the lead's own message and carried to no pane. A team has one opening ever: its request id is derived from the team alone (the only request id a carrier-less send may have), and the opening is recorded beside the team's start in the owner's records, so any second opening is `already_opened`, with or without its receipt (a restart, a recompose or an update never greets again). A host or route that differs is `opening_refused`. `--wait`, at most 540, waits for the finish; past it the answer is `unavailable` with reason `owner_not_ready`. The card of a start with no goal says so: "Your lead sends you one first message, asking what to work on."
- **After it.** The computer reads `team_added` from the addition's dispatch on, whether in flight, failed or done. An addition never handed to the updater leaves it `started`. The computer run treats `team_added` as `started`: with no intent it answers `computer_ready`, and its link intent still runs (a linked computer answers `already_linked`). Today's guide refuses Preview and Launch on a started or `team_added` computer with `use_team_run`, its stable answer there: a team is started from the workspace.

### The computer run's team intent

The computer run asks for a team start only with its team intent, `start_team`. On the prelude's first line, which is at most 1,024 bytes, the key is only ever `true`. On the start it is an object: `{"goal": "<text>"}` starts a team, and `{}` either starts a team with no goal or finishes a start whose finish never ran, as the computer's state decides. Either may carry `"again": true` (below), and so may a person's own team. The goal is 1 to 2000 code points, well formed and with no NUL; anything else, a start carrying both intents, or the key on any run but the computer run, is `invalid_request`. A goal escapes to at most 24,000 bytes on the wire, so the computer run's start may be up to 32,768 bytes (131,072 with a person's own team, below); every other input frame, the cards' answers included, stays at 16,384. The prelude's `start_team: true` is advisory: the run acts on the start's intent alone, so a rule that a connection may not start teams is the relay's to apply.

Before any card the run refuses, in this order: the run's own admission (`revision_differs`, `installation_changed`, `use_full_guide`), then `not_here` (not Linux, or over SSH: Linux first), `not_started`, and `team_start_failed` when the parts read's `team.start` is `failed`. A failed start goes on by its request (`host update continue --expected-request REQUEST_ID`), except one that was cleared and left only the team file somebody had changed (`kept_file` in `team.start`): `"again": true` passes over that one. The file stays where it is, and the card names it in `kept_file`.

While the updater works, a computer run can end earlier, with `busy`: the check of who asks can't verify services that are just being stopped or started. Try again when the update is done. An update that stopped part way isn't at work, so then such a refusal stays `unavailable`.

A start that was cut off before it was handed to the updater is no failed start: `team.start` is `none` with a `line`, and the next start clears it, whatever its preparation had reached.

- **With a goal.** A start still launching refuses `busy`, and a team already added or running `team_exists`, before any plan is made. The plan's refusals follow in the order above, then `project_exists` (no free project name: the projects folder is not a plain folder, or the first 20 names are taken). Then one card, `start_team`: the plan's whole card (`goal` word for word, `fleet`, `project`, and `team` with `owner`, `can`, `asks_first` and `members`) with its `plan_id` and `expires_at`. The card never outlives its plan. Its answer is the marked decision: it carries `actor_alias`, the name the team will see, which follows the sender-name rule (`sender_name_refused`). A no is `declined`, no answer `expired`; these, and any other ending before the start, clear the plan. After a yes, `start_team`'s own refusals (`preview_lapsed`, `project_unavailable`, and the admission again) leave nothing started. A start answers `team_starting` with the addition's `request_id` at once; the parts read then shows the start.
- **With no goal.** On `goal_unsent` (a goal not yet sent) or `unfinished` (a start with no goal whose finish never ran) it finishes that start, below. Otherwise it is a start with no goal: the same refusals and the same `start_team` card as with a goal, its `goal` null. Its finish sends nothing, and the start reads `running` with goal `none`, never `goal_unsent`.
- **The finish of a running team.** A later update, or a mission change, does not stop it: the goal can still be sent, once. It refuses `goal_unsendable`, before the card or after its yes, while the computer's current update is unfinished or unhealthy, when an update changed the computer while the card was open or just before the send, when the team is no longer there from the same team file, or when the owner or the workspace link is not the one the start was approved under. The goal is not saved as over then, so the same run may work later. Only after a changed owner or link, or a team moved to another team file, it never will, and a project change no longer waits for it: allow messages in the computer's terminal with `claudlobby host owner allow-messages`, and write the goal as a message. One card, `finish_team`, shows the start's `request_id`, `fleet`, `goal` (null for a start with no goal) and `alias` as its row recorded them. Its marked answer must carry that same name (`invalid_request` otherwise). After a yes the finish runs as the page's, from the start's own row: the client sends no completion binding. It answers `team_running` with the `request_id` once the finish settled, or `busy` when another finish holds its lock; the parts read shows whether the goal was sent.
- **With a person's own team.** `{"choices": {...}, "team_id": "<uuid>"}` starts the team a person put together; `claudlobby/team_choices.py` says what the choices hold, and `claudlobby/team_from_choices.py` makes the team file, its names and its card from them. `plan_choices` takes `plan_team`'s place, with the same admission. Its plan also binds the choices, the `team_id`, the card as shown and the Claude account folder. All of it is made again after the yes, and any difference refuses `preview_lapsed`. The team and its folder get one free name, which no team in the records has, and so does its project unless the person named it; the folder of a start that was cleared is free while it holds nothing but the changed file (`kept_file`); a bot that needs no project has none. The mission is in the team file and in the start's row; there is no goal, so nothing is sent, and the lead's first prompt (`kickoff` in `commands/setup.py`) has it greet the person. Before any plan, a standing start of the same `team_id` refuses `already_started` (one passed over by `again` stands no more), and another that waits for its finish `earlier_start_unfinished`. The choices' own refusals keep their code and carry `field`, `bot` and `team`. This start and this card may be 131,072 bytes long, and the card and its plan last as long as the run may (`ADMISSION_SECONDS`).

## An interrupted preparation

A `prepare` that is killed partway (a lost connection, a carrier timeout) leaves its own folder in `staging`. Before any child runs, `prepare` writes a record into that folder. The record names the account, the installation, the data root, the folder's device and inode, and the request's revision. Every child `prepare` runs while that folder exists keeps its temporary files inside it.

The next `prepare` removes the folder, and the record last, only after these checks:
- the folder is the only entry in `staging` and has a `mkdtemp` name;
- it is a real directory of the account, mode 0700, on `staging`'s device;
- its record has exactly the bytes `prepare` writes for it. Before any receipt exists, any full commit is accepted as the revision. Once a receipt exists, it must be that receipt's revision. A folder whose record is empty or gone must hold nothing else.

It removes the folder only after the receipt and contents checks pass and a second look at `staging` finds it unchanged, then resumes the preparation from its receipt as before. A refusal after that point (a prerequisite, the source, or an incomplete preparation) leaves the folder removed, which is harmless because it was proven to be the preparation's own. An installation already published is kept as it was.

A child that outlives the killed `prepare` holds the preparation lock it was passed, so the next `prepare` reads `busy` until that child exits. A descendant that closed the lock is not held back this way. It can write only inside the folder, and if removal then fails, `prepare` refuses and keeps the record.

`status` stays read-only and reads such a folder as the preparation the kill interrupted (`absent`, `incomplete` or `recorded_complete`), not as setup's use. `update-status` reads it the same way, so its `setup` stays `untouched`. Before this change, a kill after publication read as `recorded_in_use`.

The website sends no further `prepare` once the preparation is complete. So a folder left by a kill after publication can stay in `staging`, where it is harmless. `prepare` still refuses anything else and leaves it as it is: a folder without that evidence, anything beside it, or setup's own state. `status` and `update-status` read those as they did before.

## Updating a started computer

The preparation script reads and moves a computer it prepared with three
actions. `update-status` reports the receipt's revision, the installed revision,
whether the computer is started and the update record, if any. `update` moves a
started computer forward to a named revision from the receipt's remote and
exits; the updater carries on alone. `update-continue` continues the unfinished
record it names: a start, an ordinary update, any dispatched record, or a
finished one with health errors. It never dispatches a Preview, a prepared first
team or a prepared addition; only its Launch does. A computer that is prepared
but not started, untouched or partway through its cards, is not moved: it
answers `needs_reset`. None of the three waits for the updater, rewrites the
receipt or asks a card. `update` installs whatever fast-forward commit the
client names: the client's pinned revision decides what is installed, as it
does for preparation. The [owner SSH carrier](architecture/owner-ssh-carrier.md)
lists their requests, answers and refusals.

## Set up again

A computer that was prepared at an older revision and never started cannot be prepared again at a newer one. One whose own start didn't finish well is the same case: cut off before the updater got it or, on Linux, failed or stopped after that. The preparation script has two actions for it, `start-again-status` and `start-again`. The first writes nothing and answers whether the computer is `eligible`. The second removes what the preparation and the guide's first steps left, and only that: the install, the data (with its approvals and any Claude sign-in saved in it), staging, the settings file, the Claude program and its profile. It refuses, removing nothing, when a start finished well, when a team was ever started, when something else runs, when somebody's team file is there (move it somewhere else first), when a name in those folders is not one this product writes, when `.env` holds anything but the saved Claude sign-in, when the checkout was edited, or when the first-team folder holds something. The services of a start that didn't finish well are stopped and removed first. It never touches the first-team folder, any other unit, the Tailscale connection, system tools or the Mac runtime. After it, `prepare` runs at the new revision and the guide asks its approvals again. The [owner SSH carrier](architecture/owner-ssh-carrier.md) lists the requests, answers and refusals. It stays inert until the website admits the actions.

A team file under `data/local` that no start has taken in stops the first start before its first card, and later `fleet add` and `bot add` too. Each names the file. Move it somewhere else and try again; `fleet add --config` can then add that team on a started computer.

## Browser connection remains a separate gate

The existing workspace/owner boundary requires native identity and private ingress, explicit pairing, workspace binding and exact local launch/action grants. Managed Git preparation grants none of those. Browser reading does not grant messages, task feedback or permission decisions, and those grants do not authorize repository merges or deployments.

Pairing starts from the website's setup, which runs the guide on this computer and shows its cards. The previous supervised first-team trial is historical evidence, not acceptance of this new installation path. The managed Git guide continues in a terminal on a paired computer, as below; independent Mac/Linux cold acceptance remains open. Do not follow old sealed-release commands or fabricate approval values. The [observable-plane reference](architecture/observable-plane.md) describes the owner boundary. The optional Telegram `fleet.yaml.seed` remains an explicit operator choice, not a requirement for this team.


## The guide in a terminal

The guide reuses the managed installation, owner pairing, workspace binding and
first-team update operation. Complete the native checks and credential gate in Getting
started first. The website sign-in does not configure private ingress, provider
credentials or Git and MCP access on this computer.

**This computer must already be paired.** Pairing starts from the website's setup. On a
computer that is not paired, or whose pairing was revoked, the guide stops at once, says
so and changes nothing. On a paired one, in an interactive local operator terminal, keep
the same `CLI` and `DATA` from preparation and run:

```bash
"$CLI" --root "$DATA" host owner setup --managed-owner
```

The guide asks for this computer's exact private HTTPS origin, the absolute native
Tailscale executable, the website issuer, and the workspace app's origin. The website
gives the last two; they are distinct from this computer's private HTTPS origin.
Tailscale and Serve must already route that private origin to the guide's
private Unix socket; the guide neither configures ingress nor changes OS policy.
If these prerequisites are missing, stop before approving anything and complete
that native configuration separately.

Choose the approved existing `OWNER/REPO`, a team name and an observed native
installation directory. The default is the persistent user directory only when
the native catalog observes it. Review the displayed configuration. Keep this
terminal open through Preview. `--managed-owner` also asks you to approve a
persistent local connection service in the same operation.
Select an owned private host-policy file through `CLAUDLOBBY_HOST_SYSTEM_YAML`
before running the guide; its owned parent directory must already exist with mode0700 and trusted ancestors. The guide
does not edit the shared default `~/.config/claudlobby/system.yaml`. It preserves
your other host jobs and namespace, shows the exact ingress configuration and
only writes the owner-service entry after `ALLOW-SETUP`. A conflicting existing
owner or changed file refuses without replacing it. This does not configure
Tailscale or grant messages. Omitting the flag retains foreground-only
serving and the manual reconnect procedure.

Follow the terminal prompts to prepare connected storage, confirm the signed-in
workspace proposal and approve the exact first-team scope. Each approval is separate.
The goal, the prepared plan and the one Launch come from the website over the approved
connection. The guide then drains admitted
work, releases its runtime readers and waits for that same original update using
the stable installation entry. The wait imports no changing runtime and holds no
runtime reader; it is bounded to ten minutes with ten seconds per status read.
Ctrl-C cancels only waiting and its own status-read child, not the update or team.
With managed serving, the updater starts the approved connection at the same
private address. Connection may return while agents are still
starting. Wait for DONE, empty health errors and actual native readiness before
asking the team to work. Expired or refused access needs explicit reconnection;
the guide never silently issues authority or repeats Launch. After healthy DONE,
the same local guide reenters current source and checks current configuration,
source and operator ancestry before offering optional message approval. Enter
your canonical `human:` alias, confirm `REGISTER` if it is new, then explicitly
confirm `ALLOW-ACTIONS` for messages only. Enter/skip, decline or EOF completes
without a new message grant; already confirmed registration alone grants none.
A storage failure or interrupted effect needs inspection, not automatic retry.
Nothing is sent by the guide. This does not approve nudges, feedback or permission
decisions. The printed stable-CLI
status command remains available for local recovery. In foreground-only mode,
after DONE run the printed `host owner serve` command to reconnect.
Do not replay Launch to restore access. An older copied stable launcher
that lacks this continuation refuses automatic waiting without repairing itself.
After inspecting the original operation and healthy DONE, reopen the same guide
to finish local consent; configuration and serving are not repeated. A lost response
does not discard the retained original identifiers. Reading or downloading instructions
has not performed these steps. Ordinary setup approval covers Launch. Messages,
task feedback and permission decisions each have their own authority.

If interrupted before launch, rerun the same guide with the same choices; it
retains matching approvals and refuses changed bindings. If any launch or update
request exists, inspect its original receipt and use the returned stable-CLI
`host update status` / `host update continue` recovery. The guide refuses to
replace a retained pending operation. Do not start another setup or replay an
unknown response. After successful launch, observe native readiness and useful
provider behavior separately. Closing the foreground guide disconnects the
website's access; it does not stop bots or revoke approvals. Stop a standalone foreground
owner server normally before a later update so it does not retain a runtime reader.

### Setup with an explicit messages mark

The host also supports a guided team card that explicitly includes messages.
After a healthy Launch, the guided finish can authorize messages for that team
and submit the approved goal on behalf of the computer's operator. On a
supported Linux host the computer can start the finish. The website's setup or an
operator terminal can also start it. The host uses one retained goal request.
A later finish can resume that request while it is pending. Inspect the
original receipt when the outcome is uncertain. Sender submission, receiver
delivery and task creation each have their own evidence.

The website must supply the sender name from the bound account for this card; the
host refuses an answer to the marked card without one
([website boundary](architecture/website-boundary.md#connecting-and-acting)). The
unmarked guide above uses the separate message approval.

## Projects: a team on a new git project

The `project-team` template starts a new git project on this computer and a
team of three that works on it: a lead, an engineer and a reviewer.

```bash
"$CLI" --root "$DATA" --fleet web-app fleet setup \
  --template project-team --project-new first-project \
  --goal "Build the first version of the approved app with review" \
  --install-directory "$NATIVE_DIRECTORY" --plan-only --json
```

Setup creates the project's shared repository at
`~/claudfather-projects/<name>.git` before it writes the team's declaration:
`main` holds one starting commit, a `.gitignore` for common build output,
caches and secrets. It refuses a path that already exists unless that is the
untouched repository an earlier run made, so a rerun is safe. The name is a
lowercase letter, then up to 39 lowercase letters, digits or hyphens. The
result's `project` names the path and whether it was `created` or `reused`.

Each bot clones the project into its own folder at its first start
(`projects/<name>`); no folder is shared. The engineer works on a task branch
and pushes it to the shared repository; the reviewer reads the change and runs
the tests in an export of the commit, never editing; after an approving review,
the lead asks you to approve merging that exact commit and merges it with
`claudlobby project merge` only once you do. Only the lead may ask or merge,
the shared repository refuses every push to `main`, and no bot may change the
shared repository by hand. These guard against mistakes, not against a bot
working around them: all the bots run as one account on the computer. The bots
start in auto mode with no `git` or `gh` allow rule, so the classifier judges
each git call that no deny rule refuses, and none of them may read or change
the computer's GitHub sign-in. See [fleet.yaml `projects`](fleet-yaml-schema.md#fleetdefaultsprojects--botsnameprojects)
and [merging into a local git project](architecture/task-permissions.md#merging-into-a-local-git-project).

## Local project without a repository connection

The `local-project` template offers the same three roles for an existing local
directory. It needs no GitHub account, Git repository, PAT or MCP connection.
Select one real absolute project directory beneath the native user home locally; do not choose your home,
data/installation directory, native service directory or an ancestor of those.
Symlinked paths, authority/provider directories and wildcard path characters are refused. No project files are created or copied by setup.

The team runs like other operational teams: system guardrails, protocols and
skills, the manager check-in and the usual fleet jobs. Its bots plan, delegate,
edit inside the approved folder, install the project's dependencies, run its
tests, review and use local Git. Nobody pushes to the main branch: a change
reaches it only through a merge you approve as a task permission. Other pushes,
pull requests and messages to people outside the team happen only where the
project already has that connection, and the bots ask you first before
deploying, new spending, outside messages or deleting data. Default plugins
are not included: setup installs none into the selected Claude profile.

Its bots start in Claude Code auto mode, so a shell call outside their narrow
allow rules is judged by Claude Code's classifier instead of waiting on a prompt
nobody sees. Deny rules still refuse first. See the
[permissions model](decisions/permissions-model.md#headless-mode-behavior).
Teams set up before these changes keep their own `fleet.yaml`.

Before anyone signs in to Claude, the computer can describe this team: the lead, the
engineer and the reviewer under "You", each with one plain line, what it is equipped
with and the full instructions this computer would give it today. It
composes them in memory from the installed template and writes nothing; nothing
is started until Launch. See
[the starter team, before Claude](architecture/owner-connected-read.md#the-starter-team-before-claude).

After managed preparation, stop at the provider credential gate. Complete the
provider's interactive first-run prompts in the intended private profile before
activation; sign-in status alone does not establish readiness. Native ingress,
website login and exact local approvals remain separate prerequisites. This
option has not yet completed native/browser newcomer acceptance.

For the CLI route, replace each placeholder with its approved value:

```bash
"$CLI" --root "$DATA" --fleet local-team fleet setup \
  --template local-project --project-directory "$PROJECT_DIRECTORY" \
  --goal "Work only on explicitly assigned tasks within this local project" \
  --install-directory "$NATIVE_DIRECTORY" --plan-only --json
```

On a computer the website's setup already paired, choose this route **instead** of the
CLI fleet setup above:

```bash
"$CLI" --root "$DATA" host owner setup --template local-project \
  --managed-owner \
  --project-directory "$PROJECT_DIRECTORY" \
  --account-directory "$CLAUDE_ACCOUNT_DIRECTORY"
```

`CLAUDE_ACCOUNT_DIRECTORY` is the real absolute directory of the intended Claude
profile, not a token. Setup checks directory metadata and never reads or copies
credentials. If the option is omitted, the local terminal proposes its
`CLAUDE_CONFIG_DIR` when set; otherwise the conventional default remains unchanged.
Confirm the displayed account path along with project access. The selected path
is bound into the approved local template and its native session identity; the
browser cannot supply or replace it. Existing retained approvals are not silently
retargeted. Provider authentication and useful native work still require observation.

The terminal approves read/write access to that exact local project; the browser
can describe a bounded goal and review the frozen plan, but cannot select a path
or supply configuration. Launch starts native services and may use the provider.
After the team is ready and messages are locally approved, tell the lead what to
do, for example: “Create TRIAL.md in this project with a short description of the
team, then have the reviewer check it.” The lead records that explicit human
request as a canonical task and coordinates implementation and independent
review. This ordinary setup path leaves sending the first message to you. The
marked team card above has its own one-time goal handoff. Shell and test commands
outside the allow rules are judged by auto mode's classifier. The host account
defines the operating-system boundary. Review existing host recorder and health policy in the native consumer
plan.

Keep the original request/fingerprint/source identifiers across interruption.
Use the same receipt/status/continue procedure above, never a new setup request.
Closing the guide does not stop agents or revoke local access. Stop the exact
fleet and owned host/fleet jobs through supported public lifecycle commands;
cleanup and private network/grant revocation must be scoped before activation.
Revoke only this trial's message/setup/workspace/owner grants while a bound native
anchor (normally the recorder) still exists, then stop the recorder last. After
revocation, stop an enrolled connection service with the same stable CLI:

```bash
"$CLI" --root "$DATA" host supervision stop --host-job plane-owner --json
```

This stops only the committed owner service and proves its private endpoint and
lifetime lock quiet; it does not change Tailscale Serve or your other host jobs.
Retain a refused or unknown result rather than retrying a new action. After
all current native definitions are removed, local mutation admission deliberately
refuses an empty inventory; an idle updater is not a substitute ancestry anchor.
Do not restart workloads or weaken that guard solely to revoke stored offline grants.

### Sign in to Claude from the setup page

Existing privately configured tokens remain supported; omit this option to keep
that route. For a new subscription sign-in, the local operator can instead add
`--provider-signin /absolute/path/to/claude` to `host owner setup`. This optional
route currently accepts only the independently inspected Claude Code 2.1.325
Darwin arm64, Linux arm64 glibc and Linux x86_64 glibc artifacts, verified by
their exact file hash.
Each attempt stages one verified public executable copy (roughly 350 MiB) in
its private owner state, so an ordinary provider auto-update cannot replace the
approved executable between verification and launch. The copy is removed when
its attempt ends (signed in, timed out, cancelled or refused), unless its
sign-in process could not be proven stopped; a retry (below) also removes
a replaced attempt's copy if one is left. One setup
approval allows at most ten attempts, so about 3.5 GiB even if every removal failed. A matching version string
alone is insufficient. An unsupported binary is
refused before invocation; use your existing private provider setup instead.

Keep the explicitly selected `--account-directory`; create/choose that private
profile directory before invoking the guide. This filesystem choice does not
authenticate the provider. The data root must be private
0700 and its routing `.env` an owned, single-link regular file, mode 0600. The
operator separately confirms `ALLOW-CLAUDE-SIGNIN`: one provider sign-in (at most
one attempt ever receives an authorization code) and storage of its subscription
token on this host. This does not grant
ordinary messages, native activation, or a model turn. Website sign-in is not
provider consent or local authority.

The person starts the sign-in from the website's setup, opens the Claude link and approves
at the provider. If Claude gives a code, it goes back through that setup directly to this
computer, never through the website server, by the moment the answer names in
`expires_at`: the host's last moment for a code, 20 seconds (80 when it replaces a saved sign-in) before the attempt's own
deadline, so a code is never cut off while it is exchanged. A later code is refused, and
with no code sent the sign-in ends then and can be retried. A sign-in is not started when
the setup approval has less than 50 seconds left (110 when it replaces a saved sign-in). Linked means the token was
stored in this host's private routing file; it does not mean bots started or
passed native readiness. Preview and Launch keep their separate approvals.

The official `claude setup-token` process owns OAuth and its browser/code flow.
The host captures its output privately; token/code/terminal output are never
answered to a screen, placed in request receipts or sent through the website server. Only the
validated provider link, its deadline and finite progress states are exposed. The credential
update appends one literal token while preserving unrelated routing bytes and
refuses existing tokens, unsafe files or unsupported environment syntax. In
those cases choose local private setup/recovery rather than overwriting another
credential. Only this child receives the supported process-local auto-update/nonessential
traffic disables and browser-opener override; standard proxy, CA, temporary and
cache routing is preserved without exposing values. No global browser or
provider setting is changed.

Keep the original attempt after a lost response. Cancel or guide shutdown stops
its owned process, but cannot promise that the provider did not already mint a
token, and does not revoke one. Interrupted attempts need local attention; setup
never automatically remints or retries. Provider acceptance and native background
readiness still require an authorized real trial; synthetic tests are not those
observations.

Two endings can be retried from the browser, only before the code reached the
Claude CLI and while the setup approval has at least 50 seconds left (110 for a replacement): an attempt
that timed out (no code by its paste-by time), and one that was
cancelled (by the person, or by a lost connection that closed the sign-in). The
host records that a code was delivered before it types the code, so a restart
cannot make a later ending look retryable. A retry is a new attempt, with a new
attempt ID and a new sign-in link, under the same approval, and only when the person
chooses it. The old link and its code stop working. A new attempt still refuses a
saved credential, and one approval allows at most ten attempts. If the retry's answer was
lost, the computer may still start it: follow whichever of the two attempts it names
next. Every other ending, including a timeout or cancel after the code was sent
and an interrupted attempt, keeps the single attempt: recover setup on the computer.

When the computer cannot read Claude's reply (`unsupported_output`,
`ambiguous_output` or `output_limit`), its sign-in record also names which of its
rules refused the reply, in a `detail` column: a short fixed phrase such as
`csi final z 5` or `exit 0 without token`. Claude's reply itself is not kept: the
most a phrase can hold of it is one letter and 16 digits or punctuation marks of
what followed an escape character. It is never sent to a screen. Read it on the computer, for example with
`sqlite3 -readonly` on `state/plane/owner-access.db` under the data root:
`SELECT state, reason, detail, code_delivered FROM setup_provider;`

Before downgrading Claudlobby, finish or recover setup first. This version adds
columns to the host's sign-in record (`setup_provider`) when it approves setup or
starts a sign-in (two for a retry, then `detail`), and older versions refuse that
table: their sign-in steps answer unavailable until the record is recovered on the
computer.
