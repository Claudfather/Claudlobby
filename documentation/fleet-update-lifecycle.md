# Fleet update lifecycle

How a running fleet picks up new plugins, skills, and Claude Code binaries — **without losing a bot's working context.** North star: **no context loss**, not "no restart." Restarts are fine; losing context is the pain.

Two update classes, two mechanisms:

| Update type | Stays current (download) | Applied to a *running* bot | Restart? | Cadence |
|---|---|---|---|---|
| Selected plugin cache | `claudlobby fleet reload` refreshes plugins through `claudlobby/_runtime_scripts/reload-fleet.sh` | Keepalive sends `/reload-plugins` + `/reload-skills` when idle | **No** | Daily, `03:30` plus one minute for each fleet before this one on the host, + on-demand |
| Claude Code binary | `npm install -g @anthropic-ai/claude-code@latest` (`claudlobby/_runtime_scripts/update-claude-code.sh`) | new `claude` process at next start | **Yes** (binary swap) | Downloaded daily at `04:00`; applied via natural restarts and, if opted in, a weekly worker-only restart, `Sun 05:00` |

Binary updates take effect on the next session start. Framework and authored configuration updates use the common Git updater, which saves and stops affected consumers before publishing shared runtime files. Plugin refresh remains a separate idle-gated operation.

## Managed Git delivery

From a local operator shell, the stable launcher (`INSTALL/bin/claudlobby`) selects its own installation. [Getting started](getting-started.md) defines `CLI`, `INSTALL` and `DATA`. Check the installed `"$CLI" update --help` before changing scripts. An older installation uses the updater it already has, even on the way to a newer release. If that version cannot exclude pending inputs, wait for a reviewed upgrade path. Leave authored files and synchronization alone.

```bash
"$CLI" update
"$CLI" host update status --progress
"$CLI" config apply       # only when you want to review pending settings
```

**Software.** `update` follows the tested version of the official prepared source. It checks the installed revision, publication, launcher, updater and dependency lock. A verified same or older tested version leaves sessions running. A missing or divergent marker stops selection. A newer version may change what it ships, such as its skills, templates and scripts. It must preserve the published roster and the teams' effective settings: how each bot starts, the jobs and their times, the switches, the connectors, and your own files beside `fleet.yaml` and `projects.yaml` that a team uses. Excluded edits need no prompt. A host with a canary policy still needs its exact approval. When one of these would change, for example by a new default, or can't be compared, `update` stops before any bot does and names `host update apply`, which takes that version as it is. When a file of your own has changed since the last update, it names the file and `config apply` instead. Runtime secrets are still read at startup.

<a id="a-missing-service-file"></a>**A missing service file.** While the published service file of a bot or a job is missing from its generated folder, `host update apply` and commands such as `bot start` refuse and name it, and `update` refuses too. `config apply` puts it back: the review names the file, and after your yes it has its published content and mode again. As with every `config apply`, what runs on the computer stops and starts again. The content is proven by the hash that the publication recorded. The service manager's own copy has to match it. Where a stopped bot has no copy there, the file gets what this `config apply` renders for it, and the review says when an edit of yours changes it. The command still refuses when the service manager's copy is another version, when a job is loaded without a copy, or when a bot's whole folder is gone: bring that back from a backup. A service file that was changed by hand is never overwritten. Move your version away, then run `config apply`. `update` and `host update apply` still refuse in both cases.

**First managed Linux upgrade.** The one-time installer supports two starting points from the official source.

| Installed revision | Original preparation |
|---|---|
| `5da37808` | Fixed commit `73339db2` |
| `2502c6a6` | The same revision, pinned to that commit or prepared from `main` |

For `2502c6a6`, do not use `08be6e86` as a stepping stone. It can publish pending edits. The installer verifies the previous publication, restart notice, original defaults and local inputs before it retires the old render. It preserves inherited disk check times. Unpublished edits to a regular team file stay on disk. A linked `fleet.yaml` or `projects.yaml` must still match the published content, including absence. A link into managed files or a changed link during preparation stops the update. Keep the original preparation record intact.

Use this path only with an explicitly approved first release and a healthy completed request. Pause any automation that runs the old update command. Verify that you can recover a consistent snapshot of the installation and its data root, including private update state and pending files, before starting. Do not run the old `host update apply` with or without a version. On `2502c6a6`, even opening a settings review with `config apply` can discard the saved evidence. Wait until the installer finishes before making settings changes or using the new `update` command.

A separate clean checkout of that exact release supplies the reader the old updater lacks. Set `RELEASE` to the checkout and `FIRST` to the reviewed full commit. The first call checks the publication and may fetch Git objects. The second starts the managed update.

**Only when starting on `5da37808`.** This first upgrade changes `plane prune` even when the usual timer is off. Scheduled or manual runs can delete `tool_call` and `wip_uncommitted` events older than the selected window. The default is 30 days. A custom `--days` value can shorten or lengthen it. Other events and the ledger stay. Only an existing backlog triggers a one-time checked copy.

Run the preview first. Keep the current version to retain the old policy. Plain `--apply` refuses before replacing the updater. Only if you accept the new behavior, add `--accept-event-retention` to the second command. On hosts with canary review, check `publication_basis.event_retention_change` with the other approved effects. A new request requires fresh consent. On `2502c6a6`, the cleanup policy is already in effect. Use the two commands below without the extra option.

```bash
"$INSTALL/env/bin/python" -IB "$RELEASE/bin/first-upgrade.py" "$INSTALL" "$FIRST"
"$INSTALL/env/bin/python" -IB "$RELEASE/bin/first-upgrade.py" "$INSTALL" "$FIRST" --apply
```

If a local connector, historical input or policy cannot be verified, keep the current installation and pending files intact. Never use a named apply to get around that refusal. If the old updater already retired the evidence, leave that request alone and inspect `host update status --full`. Ignore any automatic instructions to retry, continue or apply that follow the warning, even after recovery. Use only the approved first-upgrade installer for this transition. Preserve all later edits separately and verify the complete pre-update snapshot in isolation before any operator-approved recovery. Never mix files from two update records. Without that snapshot, stop and keep the running installation intact.

The apply step installs the reviewed updater before preparing a request so it can read a held decision. After an interruption inspect `claudlobby host update status --full`. If review is required, follow the [canary decision procedure](git-render-review.md) for that exact request. For an undispatched preparation with no worker binding, use the same installer and release with `--apply --resume UUID`. This checks the decision again. For a dispatched request follow the recovery instructions below. If a refusal closes the request before cutover, the original publication stays active and the reviewed updater stays installed. Resolve the cause, then rerun the first check with that same release before starting a new request. Retire the installer and its special reader once supported installations have crossed this boundary.

If the worker dies while closing a refusal before the first stop, finish closing the original request with `claudlobby host update continue --expected-request UUID`. If the previous installation is back but its worker still reads failed, run the same first installer with `--apply --resume UUID` using the **refused** request ID. This verifies the failed worker against the refusal and the restored installation. It starts no work. After successful verification, run the first check again. A new request needs its own approval.

**After a one-time upgrade.** Run `claudlobby update` for the next software version. On an official installation that was prepared with a [fixed commit](#a-fixed-commit), this command checks that the bootstrap, installed version and tested marker all belong to the first-parent history of main. It leaves the original preparation receipt in place. A custom source, a branch or a release tag follows its existing selection rules.

The updater carries forward previously verified job times and can recover previously published Markdown resources from the local Git revision recorded at composition. It checks the bytes against the published digest. Keep that history available. `pending_files` counts declarations, so a single pending file can accompany additional unpublished library edits. If a source, connector or setting cannot be verified, leave the files in place and inspect the original request. Use `claudlobby config apply` only when you intend to review and publish the edits.

**Recovery.** Repeat `update` while its worker runs to follow the same request. If a separate `host update apply` is running, `update` reports a conflict with its request ID. Follow that operation with `host update status --progress`. Ctrl-C while watching leaves the worker alone. For an interrupted operation inspect `"$CLI" host update status --progress --expected-request UUID`. When it advises continuation, use `"$CLI" host update continue --expected-request UUID` with that same ID. Finish other pending work separately. Check the first successful jobs after restoration. A restored timer alone cannot prove a job ran.

**Scripts.** `update --json` waits for the result and emits one object. An already current installation can return the following result.

```json
{"result_version":1,"intent":"software","outcome":"current","request_id":null,"revision":"0123456789abcdef0123456789abcdef01234567","next":null,"settings":"preserved","pending_files":1}
```

`pending_files` counts observed fleet and project declaration files with differences. Several edits can share one file. A null count means unknown. On success, `revision` identifies the installed source. The package's `--version` string retains its existing meaning. A completed change also reports session and schedule evidence. Exit 0 means updated or already current, 6 needs attention, 7 signals a conflicting request and 130 means interrupted. Syntax errors exit 2.

When publication succeeds but restoration is incomplete, exit 6 can include `committed: true`, the installed `revision` and `outstanding` units. Keep the same request ID for recovery. An unknown worker outcome blocks a replacement, including a settings proposal. Check the original worker with `host update status --progress`. If the worker stopped after restoring every unit, the final result may be missing or the native service may report failure after the worker saved it. Follow the instruction to continue that exact request only when repeated observations agree. The updater verifies the installed revision, restoration and restart notice without restarting any service. It preserves the worker’s own result, including a missing result. A bot counts as deliberately stopped only when its recorded stop still matches and its service remains absent. A bot found down without that evidence counts as unverified.

The following settings and update commands apply after the first managed upgrade. On `2502c6a6` or `5da37808`, keep pending edits in place and follow the first managed Linux upgrade instructions above. Do not run the old `config apply` or `host update apply` to clear a refusal.

<a id="which-local-files"></a>**Which local files matter?** A bot can inherit Git identity and routing from `~/.gitconfig`, and plugins and permissions from its selected Claude account's `settings.json`. Its Telegram `access.json` says who may write to it. Another account's file is outside that check. An ordinary start of a bot answers two of Claude's questions in the selected account's file, `skipAutoPermissionPrompt` and `skipDangerousModePermissionPrompt`. It can also install the plugins that the team declares. A publication counts both as given, so a first start is no change. A publication keeps a fingerprint for each of these files and for each setting of the account, never what is in them. So a refusal names the file that changed. [`config apply`](git-render-review.md#publish-settings-on-the-installed-version) shows it and asks once, and for the settings of an account only you can say yes, in your own terminal. A file that only the later version reads is no change. A bot gets no link to a folder that its team mounts while that folder leads out of your home folder, or while something else stands at the link's place. If the link was there at the last update, or the mount is new in the team's file, no update takes that, and neither does `config apply`: put it right, or take the mount out of the team's file. Then run `config apply`. A mount that was left out at the last update too is no change. If a bot's account is another one than before, verify its original binding and policy. Do not publish pending edits just to clear a refusal.

**When nobody can say which file changed.** Earlier versions kept one fingerprint for all of these files together. Adding a Git name changes it, and so does a file that only the later version reads. `config apply` of such a version finds nothing to review, or can only decline. And they kept nothing at all for a team with a mount that was left out: there `update` and `config apply` say that the published settings are unknown. Leave that team's file as it is until the update is through. The way on is `host update apply` in your own terminal: before anything stops, it shows what the settings of each account hold now and asks once whether to take all of these files as they are. Check the Git file, host settings and team overlays before you say yes, and that these are the accounts your bots have used so far. Without a yes nothing changes, and a question that nobody answers ends by itself. After that update the computer keeps the fingerprint for each file.

**Existing automation.** On versions with this command, a new `host update apply [FULL_COMMIT]` after the first team is published requires clean declarations and verifiably unchanged local inputs. A local template or library edit can affect several bots even with `pending_files: 0`. If a version request cannot verify these inputs, check `host update status --full` and keep the current publication. Leave unfinished edits in place. Use `config apply` only when you intend to review and publish those changes. An older updater that cannot distinguish a software change from publishing edits needs a qualified first upgrade. Do not use a named commit to get around a refusal. A successful explicit apply takes the version with everything that version changes: its texts, its defaults, its jobs and its services. A named commit can still restart a clean installation. Use `config apply` for a settings review. First setup, adding a team, sealed conversion and previously held requests retain their own procedures. The following terminal and script behavior describes `host update apply` and `host update continue`.

<a id="notes-an-update-ends"></a>**A bot with a [note to be left alone](key-commands.md#leave-a-bot-alone-for-now) is restarted too if it runs,** and that ends its note. A bot whose session is gone stays down and keeps its note. `update` and `host update apply` name each such note once, when they begin and before any bot is stopped: the bot, until when, who set it and why. Ctrl-C still ends the preparation then. The line asks nothing and holds nothing up. After five notes it only says how many more there are; `claudlobby --fleet TEAM fleet status` shows every note of a team. A note that is set after the line isn't named, an update that goes on after it stopped doesn't repeat the line, and `config apply` ends a note without naming it.

<a id="apply-stays-until-the-end"></a>**At a terminal, `apply` and `continue` stay until the update has ended.** While the update is being prepared, the command itself does the work and every bot still runs. Then it hands over to the updater's own job and says so: `The update to VERSION has been started, as a job of its own. Closing this terminal or Ctrl-C only ends the watching.` From there on, one line shows what the update does, such as `Waiting for acme/ada to finish its turn, 3 minutes so far.` or `Starting: 7 of 18 bots, 40 of 62 jobs and services.` While it stops things, the bots in it are those that ran when the update began. While it starts things, new ones are in it too. `config apply` and `claudlobby update` check their prepared files again first, and the line says `Checking everything once more before anything stops.` until the first stop. At the end it says how the update went:

| Exit status | What it says at the end |
|---|---|
| 0 | The update is done, all that it had to start is running, and [how long each bot was away](#how-long-each-bot-was-away). `continue` also exits 0 when there was nothing to go on with, and says so |
| 6 | Why the update was refused, stopped or closed itself, or what it left down, with the command that goes on. Also when the command could not read for about five minutes how the update stands. An update that is at work does not need the command |
| 7 | Another update has taken the place of this one, or this command cannot go on with the one that is open |
| 130 | You pressed Ctrl-C. If the command was watching, the update goes on. If it was still preparing one, the preparation ended with it, see below |

- **The same command again joins the update that runs.** It names the version. That update works with the files as they were when it was prepared: after a later edit, run `apply` again when it is done. `apply` with another commit is refused while an update runs. At a terminal, so is every `apply` while a new team or bot starts, or a mission or project changes; `continue` follows those too.
- **Closed, or Ctrl-C, while it was still preparing?** Then the preparation ended with the command: no bot was stopped, and nothing goes on by itself. The same command takes it up again.
- **After an update that is done, `apply` starts a new one only when there is something to do.** Otherwise it says `Nothing to do`, stops no bot and ends with exit status 0, for a script too ([how it knows](#when-there-is-nothing-to-do)).
- **After a bad end, `apply` can go on with the same update:** once bots were stopped, or when a finished update left something down. It then says `The update to VERSION goes on`, works with the files as they were when that update was prepared, and refuses another commit. A later edit goes in with one more `apply`, when that update is done.
- **A script sees none of this.** When the output is no terminal, or with `--json`, the command prints the update's record as one line of JSON as soon as the job is started. To wait for the end, a script follows it with `status --watch --json`, [below](#follow-one-update).

**Without a commit**, `host update apply` takes the newest version of Claudlobby that passed every test, Linux and macOS, and names it. It never takes one that only waits for its tests. When you already have that version or a newer one, or no newer one is known to have passed, it keeps your version, says why and checks whether clean sessions need a restart. Running bots stop and start again, as with every update, unless [there is nothing to do](#when-there-is-nothing-to-do). The version must be one of the main-line commits of the ref that the installation was prepared with, or of `main` after [a fixed commit](#a-fixed-commit). A full commit (`host update apply FULL_COMMIT`) is your own choice and is taken as it is. For a source other than `github.com/Claudfather/Claudlobby`, such as a fork or a local folder, there are no test results: it takes the newest version there and says that it was not checked. Where such an installation was prepared with a fixed tag or commit and runs a later one by now, name the commit that it runs, if you need to restart it. Use `config apply` for settings. An address through an SSH alias of your own counts as another source. The name comes from the file `version` on the branch `tested` (see [release runs](test-suite.md)).

<a id="a-fixed-commit"></a>**An installation that was prepared with a full commit** of Claudlobby's own repository moves on too when somebody runs `claudlobby update`, or `host update apply` without a commit: to the newest tested version on `main`, and only forwards. The commit says where the installation began, not where it ends. Nothing moves it by itself. To stay on one version, don't run these two, or name the commit it runs: `host update apply FULL_COMMIT`. From a commit that is not one of `main`'s own, such as one from a branch, or from a release tag, only a named commit goes on: `claudlobby update` refuses, and `host update apply` keeps your version and says why.

#### When there is nothing to do

`host update apply` without a commit looks first, before it prepares anything. When there is no newer version, it says that it checks whether there is anything to do, which can take a few minutes. When it finds nothing to take in, it says so and stops no bot:

```text
Nothing to do: every running bot already has this version and the newest settings and keys, so none was stopped. To restart them all anyway, for example for a new sign-in or plugin: claudlobby host update apply FULL_COMMIT
```

With clean declarations, these are reasons for a restart:

- **a file is different:** a generated file is no longer what the update would write;
- **the job `update-restart-notice` was switched on or off** since the last update, whose end puts its unit in or takes it away, or that update could not do so;
- **a running bot started before something changed that it reads only when it starts:** a `.env` file at any level, a file named under `secret_files:`, the token file of its Telegram channel, the key file of a GitHub App, a connector's own copy under `state/mcp`, its generated files, Claude Code's settings (the `settings.json` and the `CLAUDE.md` of its Claude account, a `.claude/settings.json` in its folder, and what an administrator sets for the whole computer), or Claude Code itself. The times of these files tell that. A change in the minute before the start counts too, except in the settings and the generated files. No key is compared or shown;
- **anything can't be seen:** a bot's session, its last start, a file that can't be read, or the look itself, which may take up to five minutes. A start that seems later than now counts as well: the computer's clock was set back.

It can't see that one of these files was deleted, unless it is a generated one. Nor does it see a new sign-in of Claude or `gh`, a plugin, a connector or a skill that somebody added to the Claude account itself, a program of the computer such as Node.js, a change in your claude.ai account, or a Telegram channel's token file that was copied there with an old time of its own (`cp -p`): the Telegram plugin sets that file's mode at every start, so only the time that the file carries can count. A bot takes all of these up when it starts. To restart every bot for one of them, name the commit, as the sentence shows: with a commit, `apply` always runs. For one bot: `claudlobby --fleet TEAM bot restart BOT`.

A script gets the same answer as JSON, with `"dispatch": "nothing_to_do"` and the sentence as `message`.

An installation enrolled in [managed Git render review](git-render-review.md) holds a preflighted proposal for an explicit operator decision. Continuing rechecks that exact proposal. Changed inputs require a fresh render and approval.

**If the restart notice is incomplete**, a request with a software or settings selection keeps the notice open under its own ID. An ordinary update that recorded a failed notice can also retry that notice under its own request ID. For such a request, check `host update status --progress`. The bots can be back up while the last job change is unfinished. Wait while the original worker is running. When status advises continuation, run `host update continue --expected-request UUID` with the original request ID. This verifies the committed settings and finishes only the outstanding notice, without restarting the bots again. If the updater cannot verify ownership, inspect the original installation.

**Once, on a computer set up with a version from before #3699:** with the team running, run this right before the `host update apply` that brings #3699 in. INSTALLATION is `update.installation` in `host update status`.

```bash
git -C INSTALLATION/src update-index --refresh --force-write-index
```

The updater from before #3699 still runs that update, and without this it can stop half-way with the bots off. If it stops all the same, run the command again, then `host update continue`. A computer set up with this version, or already running it, does not need this.

The operator gate (the `authorize` stage) comes first, before any new operation is recorded. When it refuses with no update pending (no record, or a finished one), the refusal and its reason go only to the command that asked: a finished record stays exactly as it ended, with no `stage_error`, and the next `apply` can start. When it refuses while continuing a pending update, that record keeps the `stage_error`, as with any stage. Wherever the operator gate runs (an update's `authorize` stage, a team start, Link Claude, the computer's own setup finish, an operator command), it is read again, whole, while its only refusal is the unit catalog changing during its inventory, as it does for a while after services are restarted; so is the `prepare` stage's inventory of the current units. The waits are 1, 2, 4, 8 and then 15 s, for at most 120 s (60 s for a guide run's admission and 5 s for a foreground owner action, whose pages give up sooner); the gate and the `prepare` stage also read again when their only refusal is a loaded job that could not be asked whose it is, as on a Mac while Spotlight indexes: at most 3 more times, within 5 s of the first such refusal. Any other refusal stands at once. While the `authorize` stage reads again it holds the update lock, so another update or team start in that time refuses as busy. The gate's refusal over a changed catalog names the service, timer, socket and path units that appeared or went between its two catalog reads, and says to run the command again. On macOS the gate and the `prepare` stage read launchd's jobs in groups, a few calls in all, and compare every job: one that comes or goes, or a declared one with a new process or exit status, makes them read again. Scope, slice, mount, device and target units, which come and go with logins, terminal panes, mounts and devices, are not part of the comparison: the inventory never reads them.

<a id="a-refused-update"></a>**A refused update closes itself.** A refusal while an update is being prepared stops nothing, whether its dependencies, its `render` stage or its `prepare` stage refuses. `host update apply` gives the reason, says that nothing was stopped, and closes the update: the one before it stands again. Until the next update, `status` says the same under `closed`, and `host update continue` repeats it. The website [can ask for it too](architecture/owner-ssh-carrier.md#asking-about-an-update-that-closed-itself). Fix the cause, then run `host update apply` again, for the same version or a later one, such as one that has the repair.

<a id="one-list-of-connectors"></a>**An update puts one list of connectors into a team's `fleet.yaml`.** Where the file still has the two older lists, [`mcp:` and `integrations:`](fleet-yaml-schema.md#botsnameconnectors), `claudlobby host update apply` writes the one list `connectors:` in their place. While it is being prepared, it makes every team's files twice in memory, from the file as it is and as it would be, and compares all of them.

- **Nothing changes for a bot:** the update rewrites the file by itself. Comments, order and everything else in it stay. The file from before stays beside it as `fleet.yaml.before-connectors`, with a number at the end when that name is taken, and no update changes or removes it. The end of the update says so, and `status` under `finished`.
- **Something would change for a bot:** `host update apply` shows every change at the terminal and asks once. Without a yes, and without a terminal, the update closes itself: no bot is stopped and no file is changed. Until you say yes, this computer stays on its version and gets no later updates, security fixes included. When the comparison can't be made, the update closes itself in the same way and says why. The computer then stays on its version until that is put right.
- **Some files stay as they are:** one whose lists can't be changed in place, a link, a file outside the data root, and one that nothing can be put beside. The update goes on, because both forms are read, and names the file and the reason in the same two places.
- **You save the file while the bots are going down:** it stays as you saved it. The bots start with what was compared, `status` says that your change isn't in effect yet, and `config apply` shows it and asks before it goes in.

`claudlobby update` writes no settings file, so it only makes the comparison. It takes the published text for it: an edit that waits neither counts nor is lost. Where nothing would change for a bot, the version is taken, and the end of the update says that the file keeps its two lists. Where something would, in one team or more of this computer, the update closes itself in the same way. It names the first files that would change, each with its bot, and `claudlobby host update apply`, which shows every change and asks. It also says that until that yes this computer gets no later updates, security fixes included. `--json` then gives the reason `needs_yes`.

**Another file of yours that has changed comes first,** such as `~/.gitconfig` or a team's own template. Neither command asks about the lists or names them then. Both refuse the version and name [that file](#which-local-files). Undo the change, or take it in with `claudlobby config apply` if you want it, then run the update again. On a computer where nobody can say which file changed, `claudlobby update` names `host update apply`, which first asks about these files, and about the lists only after a yes. `--json` gives the reason `needs_yes` there too, or `settings_unknown` where an earlier version published a team with a mount that was left out.

An update that carries a change you approved, such as a mission, a new bot or your own edits with `config apply`, rewrites nothing. Neither does the update that brings this version: the next one does.

<a id="the-github-login-of-each-bot"></a>**An update writes down which GitHub login a bot has.** Without a [`github` line that names a login](fleet-yaml-schema.md#the-github-login-of-a-bot), a bot has the one that its older settings give it. `claudlobby host update apply` puts that login into the bot's own `connectors:` where nothing changes for the bot, keeps the file from before beside the new one, and says which bots got a line. It never asks about a login, and none holds an update up.

| The bot has today | Its line |
|---|---|
| nothing about GitHub in `fleet.yaml` | `github: {login: computer, guide: false}` |
| the guide `github` without its server | `github: {login: computer}` |
| the team's App | `github: {login: app, guide: false}` |

A bot that has the guide keeps it, and its line then says nothing of a guide.

These bots get no line, and their older settings are read as before. The end of each `claudlobby host update apply` names them with the reason, and says what to do where you can do something:

- one whose `gh` has a saved `GH_TOKEN` or `GITHUB_TOKEN`, with or without the App. Its `git` may sign in with something else, and a line names one login for both;
- one with the App whose `git` would reach GitHub at another address or with another login;
- one for which the line would change any other file;
- one with the App that lacks one of the App's three values;
- one with a token for `gh` in a Claude settings file, which counts before a line too, or with such a file that can't be read;
- one of which nobody can tell the login, such as with a line in `.env` that only a shell can read, with a token in its running session that none of its settings give, or with a session that can't be read;
- each bot of a file that can't be changed in place, or whose lines can't be compared. Here the update names the file.

For the first three it also says the line itself. When you want that login for both `gh` and `git`, put it into the bot's `connectors:` and run `claudlobby config apply`.

A bot with the GitHub MCP server, with the connector `github-app`, or with another login for some owners (`git_credentials:`, or `orgs:` of `github_app:`) gets no line yet, and the update doesn't name it.

Two things an update can't see. One is an address that none of the bot's checkouts has: with the App's line, `git` then reaches GitHub over HTTPS as the App where it may have used your SSH key. The other is a token that a stopped bot would get from elsewhere than its settings. With a line, it no longer counts.

`claudlobby update` writes no line.

<a id="a-refused-change"></a>**A mission or project change that stopped nobody ends as refused.** That holds whatever ended it: its own preparation, a bot at work for the whole wait, a command that didn't pause, a file that changed meanwhile, or a run that ended before its first stop. Nothing was stopped or changed. The change stays on record as refused, `status` says why under `closed`, and `config mission status` still answers for its request. Another change or an update can follow at once. The updater looks at every bot first. The change stays open for `host update continue` when a bot's session went down meanwhile and its service did not, because only this change starts it again, and when the service manager can't tell how a bot is. An approval counts for its one request, so preview the change again to make it. From its first stop on, a change is finished with `host update continue`, as any update.

These stay on record instead, at `phase: prepare` with no `job_dispatch`:

- **An update that was cut off, not refused:** by the updater's own time limit on a step, a signal, a closed terminal or a computer that went down. Of a mission or project change, only one whose program was killed, or whose job could not be started. `host update continue` goes on with it. `host update apply` with another commit closes it first, then starts that one.
- **A first installation and a sealed conversion,** after a refusal too. Fix the cause, then run `host update continue`; another target waits for this one.
- **An update prepared by an older updater** that kept no copy of the record before it. It goes on with `host update continue` only.

Going on retires the unconsented candidate render and renders again from current inputs, for the same request and target. Once the operation is finalized, bound to its job or dispatched, its render is the operation's consent, and going on never replaces it; [a file changed since](#a-file-changed-before-the-first-stop) has its own way in. A team start is the exception, below: it counts only once its preparation has finished. For the first team of a new installation, a preparation that was refused or cut short is only finished by the next `host update continue`, which starts nothing and says that the team is prepared, not started. `status` says the same in `prepared`, with the next command. Review it, then run `host update continue` again to start the team. While the cause lasts, `continue` gives the reason again. After a `fleet setup --plan-only` that succeeded, one `continue` starts the team.

A `.env` file is no input of an update, at any level. A key can be saved or removed at any moment, the stop and the start of the bots included, and a bot reads the newest one when it starts. The render uses only the on/off switches in those files, such as `SESSION_EXPORT_ENABLED`, and its plan records what they resolved to, `0` or `1` for this computer and for each team. When one changes before the `prepare` stage, the same run says so and renders again, as often as it takes. When a new render still has a switch's old value, another one would too: the run says so and goes on with it. After that the approved contents are published as they are, and `status` adds `switches`: its `message` names the switch, the file that sets it now, and that the next update uses it. A plain `status` compares them, and only while no run is at work or about to be; `--full`, `--progress` and `--watch` do not. Before the approval, an update stops while every bot runs when a `.env` file, a bot's own included, can't be opened, because no bot could start with it. `apply`, `continue` and `status` name the file, and [the update closes](#a-refused-update): make it readable again, then run `claudlobby host update apply`. After the approval the update goes on, and a bot can't start while its file can't be opened: `status` names the file, and `claudlobby host update continue` brings the bot back once it can be. When the switches can't be compared for another reason, such as a file that is not text, the run and `status` say why, and nothing stops. A reviewed mission or project edit is not rendered again: its own check refuses it when a changed switch changes a generated file, and the next update uses the switch.

Between `render` and `prepare`, while every bot still runs, the `connectors` stage installs the pinned connector copies the rendered teams need, with the new version's own code and the installer of `host cache warm`. It finds npm and uv on the daily job's `PATH`, and while it works `apply` says how many copies are left. An `apply` that ends early, such as with its closed terminal, takes the stage and its installer with it, and `host update continue` goes on. `update.connectors` in `status`, and in what `apply` prints, names each copy: `present`, `installed`, or why it is missing, and `apply` prints one line for each missing one. A copy's reason goes through the updater's redaction before it is kept or printed. A copy that fails never stops the update. One that hits the 1,200 s limit is stopped with everything it started, and the copies after it still install. Its servers start through npx or uvx until the daily `connector-copies` job, or `host cache warm`, installs it; `host doctor` names it, with the update's reason. After a download the candidate renders again, so an input that changed meanwhile is taken as it is now. `host update continue` skips a finished copy. `step` in place of a copy's name means that the stage itself could not run, as with a target older than the stage. These rows say what that update came to and never make it read as failed; `host doctor` says what is missing now. Reviewed mission and project edits skip the stage. Nothing is agreed yet at that point: when `prepare` then refuses, the copies stay for the next try.

<a id="what-the-check-of-the-configuration-warned-about"></a>**What the check of the configuration warned about** is said before any bot stops:

```text
update: the check of the configuration has 12 warnings, 1 of them new since the last update. None of them stops this update.
  [skill-missing] example/ada: a declared skill or skill folder is not in any library/skills/
To read them all in full: claudlobby --fleet example config validate
```

An update gives a line only to what is new since the one before, and a first setup to every cause: ten lines at most, missing credentials first, then the number of the rest. With nothing new, one line has the number and the command. A line names the category, the team, the bots and, for a credential or a flag, its variable. It never shows a value or the warning's own text, which can quote what somebody wrote into a file; `config validate` shows that text. A `token_env` that doesn't look like a variable's name is left out of the line, because somebody may have put the token itself there.

No warning stops an update or changes how it ends. `warnings` in `host update status` says how many there were. The list is `update.render_warnings`, in `status --full` and in what `fleet setup`, `apply` and `continue` print with `--json`. A reviewed change to a mission or a project says nothing and keeps no list, so the update after it names every cause again. The update that installs this change says nothing yet, because the version before runs it. The next one names every cause.

<a id="a-file-changed-before-the-first-stop"></a>**A file changed before the first stop.** The updater's job looks at every file the update was prepared from once more before it stops anything. When one has changed, such as a team's file, it refuses, and `status` names the file, says that no bot was stopped, and gives both ways on. An `.env` file is none of them: a key or a switch that changes there, or a file that can't be opened, never closes an update or makes it refuse here. To go on without the change, undo it, then run `host update continue`. To take it in:

- **An ordinary update:** run `host update apply` again, with any version or none. It closes the stopped update and starts a new one, with a new request id, from the files as they are now. `host update continue` looks at the files itself first, and refuses with the same words while the change is there.
- **An added team or bot:** run `host update continue`. It clears the start, shows the last finished update again and says "Plan it again".
- **A mission or project change:** [it has ended as refused](#a-refused-change). Preview it again.

This holds only while the update has touched nothing: no bot, timer or other service stopped, parked or asked for its checkpoint, nothing committed, and the job over. From the first stop on, the update is finished with `host update continue`, as ever. A first install and a sealed conversion are never closed this way. An update that was prepared by an updater older than this can only go on without the change. So can one with a bot that went down by itself meanwhile: no bot can start while the update waits, and only this update brings that bot back. The refusal names it.

Closing, for whatever reason, first writes `state/closed-updates/REQUEST_ID.json`: the reason, the time and the file that changed, if one did, never a value from it. `host update continue --expected-request REQUEST_ID` answers with it afterwards. From then on the closing is finished before anything else, even when the change is undone meanwhile or the power goes, and until then `status` says that the update was closed. It takes this update's own restart marks off the bots, removes the render, the checkout and an added team's file (one you changed is set aside, as below), and last puts back the record this update had replaced, which waits in `state/update-before-REQUEST_ID.json` until the update ends. It sends no second alert. The small `quiet-REQUEST_ID` folder in `state/update-work` stays, as after any update.

When an update, an addition or a reviewed edit begins, the updater first keeps the times of the update before it in `state/ended-updates/REQUEST_ID.json`: its two versions, when it began to stop the bots, when its run ended, and how. A refused edit is not kept there, because it stopped no bot. `claudlobby host update history` reads these files. Nothing deletes them: there is one small file for each update.

A team start on a computer started with no team is an addition (`addition_scope` in the record). The operator gate admits it first. It checks the committed configuration against the plan the person approved, writes its record, then the team file (a hidden temporary file beside it, then linked into an empty place, never over a file already there), then an unfinalized render, which it checks against the plan: the team file's bytes, the installed revision and the host settings file as that render read it (the updater reads it itself). Only then is it finalized and dispatched. A start whose preparation stops before it finishes, refused or interrupted, never starts later and never blocks the computer: the next `host update apply` or `continue`, start or team start, once the operator gate admits it, first clears it, retiring its render, removing its candidate checkout (by force when a hard stop left it part made), removing the team file when its bytes are still the approved ones, then putting back the record of the last finished update, so `status` shows that one again. A team file whose bytes changed is never deleted: it is renamed beside itself to `fleet.yaml.set-aside-REQUEST_ID`, so renders go on, and the entry prints where it was kept. An addition whose preparation finished (`phase: quiesce`) is consented, because only an approved team start gets that far, after its render matched its plan: its team start dispatches it by its request id, and a plain `continue` dispatches it too, while `continue --expected-request` and `apply` refuse it. When a team start from the workspace was cut off right there, prepared and not dispatched, the next one clears it the way [an update is closed](#a-file-changed-before-the-first-stop), and the person approves a new plan; `fleet add` and `bot add` never clear one. Once dispatched, it is continued like any update. When registering the new team's names fails or is cut short, `continue` registers them again; an entry that is already there is not written twice.

A team can also be added beside the ones already here. Keep its file outside `local/`, read the plan, then start exactly that plan:

```bash
"$CLI" --root "$DATA" fleet add --config new-team.yaml
"$CLI" --root "$DATA" fleet add --config new-team.yaml --start REVIEW
```

The first command only reads. It names the team, its bots and the bots already here, because every running bot on the computer finishes its step, stops and starts again; one that is stopped stays stopped. A bot with a stop that still waits (`bot stop`, `fleet stop`) stays down too, and so does a lead that was to stop after its team; the plan names each. It prints the `REVIEW` to give back; when a bot is asked to stop, or started again, after that, the start asks you to plan again, because other bots would restart than you read. The second is the same addition as a team start's. It refuses, and leaves every team, bot and file as it was, when the name or service prefix is taken, the team's folder holds anything else, another update is unfinished, a bot is at its usage limit or signed out of Claude, recording is switched off for the team (`PLANE_EMIT_ENABLED=0`; the refusal names the file), or the plan no longer holds. It also refuses when anything already on the computer isn't live yet: the committed teams are rendered again and must equal what was last published, and what they are made from must not change before the new team is prepared, so no other edit is published with it. (A bot reads its `.env` files at every start, so a changed value there takes effect when it restarts, as after any restart.) Run `host update apply` for that edit first. Only the new team's names are registered, at publication; every other team must keep the ones it has. If the job stops part way, `host update continue` finishes it. A file of any team, the new one included, other than an `.env`, that is edited after the start and before the first bot stops makes the job refuse with every bot still running, and there are [two ways on](#a-file-changed-before-the-first-stop). The `claudron` program found on your shell's `PATH` is part of what is rendered, so run the command from the same kind of shell as your updates. An ordinary update still refuses a team file that nobody added.

A team can bring its own `library`, `.env` and `projects.yaml`. Put them into its folder, `local/TEAM`, before you plan it, and keep only its `fleet.yaml` outside `local/`. The plan names what it found there and checks the team with it, and the team uses it from its first start. When something in it changes between the plan and the start, the start asks you to plan again. Anything else in that folder refuses the plan and is named, and so does a link. Only a `fleet.yaml.bak`, a `.env.lock` and the Finder's `.DS_Store` may stay. A start that fails takes back the `fleet.yaml` it wrote, and leaves the team's other files as they were.

A bot can be added to a team that already runs here (`bot create` is for a team that has not started yet, and refuses this one). Write its name and the settings it would have under `fleet.bots` in a file of its own:

```yaml
name: designer
expertise: [project-team]
mission: Draw each page before it is built.
```

```bash
"$CLI" --root "$DATA" --fleet TEAM bot add --config new-bot.yaml
"$CLI" --root "$DATA" --fleet TEAM bot add --config new-bot.yaml --start REVIEW
```

The plan shows every setting and the bots that restart. The bot takes the team's defaults for the rest and reports to the team's lead. The start is the same addition as a team's, with the same refusals and the same way on after a stop. The updater writes the bot into the team's `fleet.yaml` only when it publishes: at the end of `bots`, in the lead's `manages` when the lead has that list, and in `workers` of the one group the lead manages. Every other line stays as it is, comments included. It refuses a file it can't add to that way, such as one whose `bots` are written on one line.

The plan checks the finished bot's permissions, including inherited settings. It refuses custom hook commands in the new bot's file. Read both the bot's entry and its team's defaults. Check the environment, MCP servers and rules for individual programs yourself.

For Claude Code, the plan checks `bot.conf` and `.claude/settings.local.json`. It refuses unknown start options, skipped permission checks and unrestricted command access unless the expertise grants that access. The plan calls out unrestricted access. On a mixed team with fleet hook injection off, the new Claude bot can request the packaged hooks through [its own system defaults](fleet-yaml-schema.md#fleetsystem_defaults). A change to those rendered settings or their file mode invalidates the review.

For a qualified Codex worker the plan shows its read-only policy, network restriction and task command decisions. Adding it requires a fresh private home. Before publication the updater compares the staged policy, hooks and startup files with the reviewed plan. A runtime that hasn't qualified stays blocked.

A new bot starts without Telegram, because it can't be signed in before it runs and its start would fail. If the team's defaults have a channel, write `channels: []` in the bot's file, and turn Telegram on in the team's file later. A name an earlier bot of the team had is refused, while its folder or its history is still here, so that the new bot takes over none of its keys, tasks or messages.

A team that was put together in the workspace, with a lead and several jobs, can also get a bot from there. The person chooses it as for a new team, and approves one card; the computer names it. It joins as a reviewed change of the team (`bot_edit.py`), like a changed mission or project: the file gains the same lines as with `bot add`, and before anything stops the updater proves that the candidate brings this bot, its service and its own files and nothing else, and that every bot may do exactly what the card said. A team whose file gives its bots a connection, a hook, a plugin, an allow rule or another way to start takes no bot this way, because the card couldn't say so.

A bot that works alone can get another one this way too. The team's file then comes out as if the team had been made with both. If the one that was alone is made to lead, it runs the team, and its skills and first words change with it. Otherwise the new one has to be made to lead, and runs the team from the first moment: the first one's skills, first words and signature change, and the updater accepts another registered lead only for this team, in the place of this bot. The first one keeps its folder, its conversation and its tasks. Once both are up, each reads who runs the team. Bots that come after the new one in the computer's start order may wait a few seconds longer when they start.

Another bot of such a team can run it from the workspace, on one card as well (`lead_edit.py`). The two bots change places in the team's file, which comes out as if the team had been made with this lead. Before anything stops the updater proves that the candidate brings this lead and nothing else: that every bot may do exactly what the card said, that only those two bots' skills, first words and signature change with it, and that both are registered on this team already. Both keep their folder, their conversation and their tasks. A lead starts before the others, so every bot's place in the computer's start order may change. Once they are back, the new lead reads that it runs the team and how many tasks are open, and the other one that it doesn't.

A bot can be taken off such a team from the workspace too, once every bot of the team is stopped (`off_edit.py`). The team's file comes out as if the team had been made without it, and the bot that runs the team, or the last one beside it, can't be taken off. Before anything is moved the updater proves that the candidate lacks this bot, its services and its own files and nothing else, waits for the commands that began earlier, and looks once more that the team is down and that the bot's folder can be moved. A file that somebody saved since stops it there, with nothing moved. Then the bot's folder and its own key files go to `state/left/REQUEST_ID`, each by one rename, with a `left.json` beside them that says whose they were. The candidate is published after that, and what the owner approved for the bot and nobody used is taken back before the update says `done`. The team stays stopped, and `bot start` and `fleet start` of it are refused until the update is through: `host update continue` finishes one that stopped part way. Once the team runs again its lead is told once, in its session, how many open tasks the bot still has and what to do with them. It is told nothing when there are none, and nothing when it began a new conversation, because its brief lists them. Every bot on the computer has two rules about that place, whether or not a bot has left; a computer whose bots don't have them yet needs an update first.

When a stage refuses, `host update apply` and `host update continue` print its reason, as `status` does. Taking a bot out of its team's file by hand isn't supported: the refusal names the bot and the file. Put it back, then run `host update apply` again; `bot stop` leaves it down. Any other refusal that the candidate removes native consumers names the units it would remove. If a listed unit is a host job, it may be armed only by this computer's host policy, which leaves the candidate when `CLAUDLOBBY_HOST_SYSTEM_YAML` does not name that file ([host overrides](system-yaml-schema.md)). The stable CLI of a browser-set-up installation names its own family's `host-policy/system.yaml` when the variable is unset, as its units do; an explicit variable wins.

`status` leads with `update.phase` and `update.target`, unless a finished update left something down (below). It preserves fields such as `request_id`, `config_fingerprint`, `stage_error` and `runtime_wait` at their usual paths. The `omitted` section gives sizes and counts for `consumers`, `scope`, `quiet`, `candidate_config`, `publication` and `health_errors`. For consumers it also counts each `park`, `stop`, `restore` and `checkpoint_state` value. `record_written_at` gives the last save time. `host update status --full` prints the entire retained record, including each unit’s progress and error details.

When the last run ended early, `status` adds `stopped`. Its `message` says in words where the update was, when it stopped and why; `next` is the command that goes on with it, `claudlobby host update continue`, the same on macOS and Linux. When that run left bots stopped, the message and the alert say so: the team, or how many of its bots. `status --progress` and `--watch` print the same message. A run whose process was killed, or whose computer went down, saved no reason: `stopped` then says so, with the last time the record holds. Status finds that out by looking for the process, and saves nothing. A finished update stays finished when its temporary checkout cannot be removed at the end: `status` then adds `finished`, whose `message` says that the folder is still there. When the clean-up was only cut short, the next update removes the folder first. When the clean-up refused, for a changed file in the folder say, the next update refuses for the same reason, so the message gives that reason and the command that removes the folder.

A finished update can have left something down: a bot, a service or a timed job. Every report of it then opens with the same sentences, which name each one, its team, why, and what goes on with it: `ada (team acme) could not start: it did not report ready after its start.` `status` puts `stopped` with these sentences before `update`, `--progress` and `--watch` begin with them, and so do the updater's last line, the alert and the Plane event. A timed job that could not be put back is named as one that is off. On Linux a computer's own first start, one without a team, asks the recorder and the owner service, if it is on, once more at its end, because the service manager also calls a service started that stops right after. One that doesn't answer within 15 seconds is named as well: `The recorder (plane-daemon) of this computer was started, but it does not answer and may keep stopping.` `host update continue` asks these two again and doesn't start them. An owner service without an address in its settings that runs and only waits for this computer's name on Tailscale is not named, though such a start takes the 15 seconds longer. The reason comes from a fixed set, made from how far the record shows the restore got. The error's own text stays in `status --full` and in `update.health_errors`, because it can hold a path or a value. When the last run was cut off as well, the sentences add during which stage and when, and that `status --full` has the reason. Where a full disk kept the run from saving it, the alert says that instead. The lead of a team with a bot that is not back is told so by the same sentence, and is told nothing more once the bot returns.

What failed keeps nothing else down. The restore brings the recorder back first, then the owner service, the other services, the bots, and last the timed jobs. The timed jobs start once this pass has tried every service, whether each came back or not, so one bot that cannot start leaves every team its watchdog, checks and alerts. A pass that was cut off before it came to a service starts no timed job; the next `host update continue` does. On Linux a timer also waits for the service it starts.

<a id="the-lead-of-a-new-team-is-up"></a>**The record says when the lead of a new team is up.** An update that adds a team writes `lead_ready` into its record, once for that team: `{"TEAM": {"unit": "UNIT", "at": SECONDS}}`, with the lead's unit and the time in seconds since 1970. It writes it when three things hold: this update started the lead itself and saw it ready, nothing has failed to come back so far, and the lead's own first prompt is in. It looks after each bot's turn and never waits, so the field can come a bot or two after the lead, or not at all. An update that was cut off and goes on later with `host update continue` writes it for a lead that the earlier run brought up, and never a second time: the first time stays. No other update writes it, and a record without it says nothing about the lead. `status` shows it as `update.lead_ready`. The field is a cue for the computer's own [finish of a team start](first-team-setup.md), which can then allow the person's messages while the other bots still start. It gives no permission: that finish reads the lead's own row, `update.consumers.UNIT`.

Meanwhile a bot whose service is not back, with its unit missing, masked or not loaded, is left alone by the watchdog and the fleet pulse: nothing they do could help it, and the pulse's advice to start it would be wrong. Both read the update record through one rule (`bots_not_put_back` in `installation.py`), and a record that cannot be read leaves out no bot. Nor is a bot left alone when the service manager gives no clear answer about its unit: an alert too many, never one too few. One that the update found paused is treated as it was before the update. A bot whose service is back, though its start failed, is watched as ever, so the system or the watchdog may bring it up before anybody continues. The reports still name it then, until `host update continue` looks at it again: that starts nothing that already runs, but for a bot that still waits at a first-use screen of Claude's (below). `bot start` alone does not put a bot back in the watchdog's care; `host update continue` does. A bot that runs again before `continue` comes to it, by `bot start` or after a reboot, is taken as it runs.

**Claude's first-use screens.** Until a person has opened Claude Code once on an account, it opens with two screens, the text style and then its security notes, and `claude auth login` does not get past them. A bot's window can be the first to show them, and nobody presses Enter there. The start sees which screen it is and says so at once, with what a person does: open `claude` once in a terminal on this computer (on the account the bot uses), keep the text style and press Enter past the security notes. Then `host update continue` starts the bots of that update again that still wait there, and `bot start BOT` does so for one bot. A window that asks "Trust this folder?" is named in the same way. There the new start is mostly enough, since a start enters the bot's folder as trusted. If the bot's folder lies in a git repository, Claude can ask "Trust this repository?" instead, which that entry doesn't answer: a person opens `claude` once in the bot's folder and answers Yes. When a bot's instructions bring in files from outside its folder, Claude asks whether it may read them. The start names that question too and never answers it: a person opens `claude` once in the bot's folder and answers, and the next start goes on with that answer. `bot status` names such a bot too.

Once the timed jobs are back, the pulses remind of an unfinished update once a day: the alert's own sentences, to the people whom the alert went to. An update that stopped while they were off has its one alert only. The first reminder comes a day after the last run ended, so a `continue` that fails again counts from its own alert. The teams' pulses share one mark, `state/update-reminder.json`. It gets the new time only when the reminder has gone out, and its lock lets one pulse send at a time. Before that it is written with the time it holds. Where that fails, on a full disk say, no reminder is sent, because it would go out again at every pulse; the pulse's log says so. The reminders stop once nothing is left unfinished.

While the job runs, `status`, `--progress` and `--watch` say what it runs now and since when (`running`), for example `git status` or the quiesce stage. `--full` prints the record alone, without these words.

<a id="how-long-each-bot-was-away"></a>**How long each bot was away.** Once an update is finished, `status` adds `bots_away`. Its `message` says how long the bots were away and, when the update had to wait for a bot's turn to end, which wait was the longest: `3 bots were away 5 to 8 minutes. The longest wait was 3 minutes, for acme/ada to finish its turn.` `--progress` and `--watch` print the same words, and the updater's job says them at its end. A bot is away from the moment its stop begins until the update sees that it is ready: on Linux, where the bots come up together, that can be a little after it was, because the update looks at one after the other, and longer after it when a bot before it does not come up. The update knows that time only for a bot that it stopped and brought back itself. The sentence counts the others that it stopped as well: `3 bots were away 5 to 8 minutes, and 1 more has no time.` Such a bot stayed down, somebody else started it meanwhile, it came up only after the update had given up waiting for it, or the update was cut off before it looked at it. Nobody saw when that was, and it may have been away the longest. A bot whose session was already gone is not counted. `status --full` has the times of each bot under `update.consumers.UNIT.times`: `stopping`, `stopped`, `starting` and `ready`, in seconds since 1970, and in `waited_s` the seconds that the update waited for the bot's turn to end, without a wait that was cut off together with the updater. `ready` is null after a start that did not report ready in time. The JSON of `--progress` and `--watch` has no such field, because an installer accepts only the fields that it knows.

Compact `update.health_errors` carries the complete error map if its JSON fits in 1 KiB. If only the names fit, each failed unit maps to `null`. Larger sets appear as the failed unit count. Missing health evidence at DONE or a malformed health field appears as `"unknown"`. Previously published browser readers can display the complete names or refuse the count or unknown value. A new browser reader requests a bounded projection with aggregate progress, clocks, dispatch outcome and the failed unit names for the original request. It falls back to earlier read-only status commands only when the updater rejects the option as unsupported.

`config diff FINGERPRINT` reads the exact retained Git render. `config diff` without a fingerprint compares committed owned generated outputs with current disk state; it does not silently adopt pending authored edits. `--bot` limits that current report to the selected bot. Both reports expose metadata/digests, never secret bytes. `content` means bytes/kind/link/tree entries differ; `mode` means permissions alone differ; `unchanged` means the compared owned state matches. Ensured directories own their mode, not mutable children.

<a id="whose-claude-md-grows"></a>**Whose CLAUDE.md grows.** For a pending render, `config diff FINGERPRINT` also compares each bot's installed CLAUDE.md with the new one. It shows the bots whose file grows, by how many characters, and which parts grew:

```text
CLAUDE.md grows for 2 of 8 bots:
  acme/ada: 84,210 -> 86,900 characters (+2,690)
    +2,400 Protocols: Dispatch
    +540 Guardrails: Never push to main (new)
    -250 in other parts
  acme/ben: new, 61,300 characters
```

A part is what stands under a heading, down to `###`, and is named by the headings and not by its library file. A part's name is shown without hidden characters. If a heading stands more than once in a file, its parts are numbered (`Principles (2 of 2)`), or counted together where they cannot be told apart, and the line says so. If an installed file is gone or has changed since the render was made, the line for that bot says that its growth is not known, and why. For each bot, at most the five parts that grew most are named, and the rest is one sum. With `--json`, `claude_md` has one row for every bot, with all the parts that grew. This only shows: no size stops an update. An update that does not wait for an [approval](git-render-review.md) goes on without showing it; `bot show BOT` gives the size of a bot's CLAUDE.md by part at any time, from a fresh render.

<a id="a-teams-timed-job-turned-off-or-on"></a>**A team's timed job, turned off or on.** The team's `fleet.yaml` decides which of its timed jobs run: a job under `defaults.jobs` by [`enroll`](fleet-yaml-schema.md#fleetdefaultsjobsnameenroll), the code audit sweep by [`fleet.sweep`](fleet-yaml-schema.md#fleetsweep), and a briefing by its slot in [`briefing`](fleet-yaml-schema.md#botsbotbriefing). An edit there takes effect with `config apply`, at the version that is installed. Before anything stops, the update says which jobs it turns off or on. It stops a job that it turns off together with everything else, and does not start it again. It removes that job's units last, after it has tried to bring everything else back. `status` adds `jobs` for the latest update, whose `message` says which jobs it turned off or on, and which one it left off and why. A job that could not be turned off is named with what else failed, and `host update continue` tries it again.

- **Off goes by what the file says now.** A job that is off in the team's settings is turned off, also when somebody installed or paused it by hand.
- **On goes by the change from off to on.** A job that is on in the file and that somebody removed by hand stays removed. To have it back, turn it off in the file, apply, turn it on and apply again.
- **A job that this computer holds back stays off.** When the file turns on a job that is paused or switched off here, the update leaves it that way and says what to do.

The first update from a version without this changes no job yet: it starts with the next one. If the file already turns off the sweep or a briefing by then, that first update is refused before it stops anything: put the setting back, run `host update continue`, then turn it off and update again.

Turn a job off with `enroll: false`, the sweep with `enabled: false`, and a briefing by taking its slot out of the file. Don't delete a job that the team's file defines itself: an update that would remove a unit is refused. (Without its entry in the team's file, a job that ships with Claudlobby goes back to its shipped setting.) For the same reason all timers at once (`system_defaults`) can't be turned off on a team that already has them, nor, on Linux, can the sweep or a briefing slot that is the team's only timed job. The computer's own jobs and services can be turned on in this computer's `system.yaml`, but not off.

New configuration commits before consumer startup. A failed consumer remains visible in update health without revoking the committed configuration. Existing jobs/starts participate in the runtime-use fence; the updater drains admitted work and preserves stopped/disabled consumers and schedules, except a team's job that its file turns off (above). A canary needs its own installation/data root and native labels, not another fleet inside a production root. `host update continue` looks at a failed bot again: one that a person has stopped since counts as settled, and so does one that was asked to stop during the update and that somebody has started since.

Last, after it has tried every service, the update brings the plane registry up to date (`claudlobby plane registry`, and the equipment and inventory views that read it). It compares each team's recorded rows with what it published, as `plane registry --verify` does, and scans teams to record the rows that differ. A scan covers its team's own rows and those that other teams can have too: the computer, the shared library, a vault. So the team with the most differing rows is scanned first, and another one only while it still has a row that no finished scan has brought in. A team that did not change gets none, and a library text that no bot uses takes one scan in all. An update that was cut off and continued compares again, so a team it had recorded gets no second scan. `update.registry_scans` in `status` names each team that was due for a scan: `recorded`, or why that failed, while a row of it is still behind. A team whose recording was off when the update was approved (`PLANE_EMIT_ENABLED=0` or `PLANE_EMIT_DISABLED=1` in its `.env` tiers) is not compared, so every update names it, as `switched off`. A failed scan does not make the update read as failed: `status` adds `finished`, whose `message` names the team that the registry still shows as it was, and the next update tries again. A new team or a new bot is different: its scan runs before it starts, and the update stops there when it fails.

The sealed-release routes (`host activate`, its resume, rollback, adoption and repair/abort modes, `config plan --release` and `migration plan`) are retired as public execution paths; this guide does not describe them as instructions. Historical release/activation/migration evidence remains inspectable with `host releases`, `host status` and `migration status`. Do not delete pending historical evidence to bypass an existing-host conversion or restore requirement.

### Follow one update

`apply` and `continue` [follow their own update at a terminal](#apply-stays-until-the-end).
To look at an update without starting one, or from a script, run the installed
launcher on the selected computer from an operator shell. The first command reads once. The second follows the original request even
when a runner enters the same attempt again.

```bash
"$CLI" --root "$DATA" host update status --progress --json
"$CLI" --root "$DATA" host update status --watch --expected-request "$REQ"
```

Both options accept a canonical request UUID. Without one, watch binds the
first request it reads. Ctrl-C ends observation only. Reconnect with the
same UUID. No read takes the update lock, starts a worker, approves a
preparation, sends a message or attempts recovery.

- **Waiting** means the verified worker is waiting for native idle or
  draining runtime readers. Let a busy manager finish its current turn.
  A sustained wait calls for investigation while watching the same worker.
  An earlier error is historical. **Resolving** means a live worker has
  recorded an error or outcome and may still be exiting.
- **Unknown** includes an old coordinator without runner entry evidence,
  a record that went on to another attempt, entry or phase, or whose job
  ended, during the look, unavailable retained support and
  inconclusive native state. A replacement worker can use the same job name. Live entries
  require matching process start and native membership evidence.
  Recheck the original request and inspect local `status --full`
  and the native job privately. Record age alone never proves interruption.
- **Interrupted** or **refused** can offer continuation after the exact job
  is inactive and the original request passes the continuation check.
  Resolve the blocker first. Return to setup for an undispatched team.
- **Health issues** can remain after the configuration committed. Resolve
  them on the original request. Even a healthy restore leaves the next
  scheduled run unverified until there is evidence of actual work.

With `--json`, each observation emits one `progress_version: 1` JSON line
of at most 32 KiB. `request_id`, `attempt`, `entry_seq` and `phase` identify
the work. `worker` reports the verified native state. `automatic` is true
only for a live entered worker within the applicable limit. `wait` identifies
the current blocker. `units` breaks completions into bots and other units,
excluding failed restores. Its `running_done` and `running_total` leave out
bots that were down when the update began, and new ones while things stop. `checking`
is true before the first stop of an update that checks its prepared files again. `schedules.success_after_restore` stays null
because some schedules have no work signal. `record_written_at` is separate from
`last_progress_at`, `since_unit_s` and `stage_inactive_s`. `since_unit_s` counts
from the last unit done, or in a restore tried without success, which `units`
leaves out. Missing timings are null. `omitted` counts private health errors when available.

After a healthy update, CLI progress can include `schedules.jobs`. A timed job leaves its result once the restore has ended and its own schedule is back, whatever else is still down, and a run before the last `continue` counts. For each
supported job, `expected` counts enrolled fleets. `verified` counts complete
results in the latest recorded checks since restore. For example,
`keepalive 1/2` means one of two fleets has verified checks. Inspect the
other fleet at the next scheduled run. A continuation can verify new work
after restore even if the earlier pause duration remains unknown. Never
trigger a catch-up from this display.

* Keepalive requires a verdict for every member except a verified, unchanged
  stop with no installed unit. Pulse names each published service, and a
  stopped verdict requires the same proof. A stop file alone can suppress
  an alert but cannot verify work. Other members require successful session
  and pane reads. A failed tmux lookup cannot distinguish a missing session
  from a refused query. Pulse must finish its overdue, failed-unit and
  critical-event reads. A refused task escalation, idle-worker or browser scan also leaves
  the sweep unverified. An observed service fault can still count as work.
* Session export checks every member, including stopped ones. It needs
  acknowledged committed or duplicate output. `empty` counts complete polls
  without output. Skips, refusals and spooled work remain unverified.

Each supported job clears its previous observation before recording a new
tick. Counts can drop while a tick runs or if storage fills up. If the state
directory becomes read-only, the last recorded check can outlive newer
invocations. An incomplete tick, an older launcher or missing evidence
cannot establish success. These observations
show work under the published settings. They do not establish what triggered
the invocation, when the next tick is due or whether a bot is healthy.
Browser v2 retains its existing aggregate fields.

The optional `coverage` object describes the current request. Its `fenced_at`
marks the save that first fences native starts, which can precede dispatch.
`committed_at` marks the observed configuration commit that admits restores.
Old records, inconsistent clocks or an unverified worker can leave the object
or its fields null. No history carries over to the next request.

Within `coverage`, `schedules` includes previously active timers and loaded
launchd schedules, including the keepalive schedule. `recorders` covers active
ingest services. For each group, `quieted` and `restored` count observations
from this runner entry. A unit may count in both. `uncertain` counts units
without a confirmed pause or whose restoration has started without complete
evidence in this entry. `longest_quiet_s` measures the longest observed
interval from a verified quiet unit to its resume request. Open intervals
have no duration. Native startup can take longer.

On Linux, `coverage.schedules.release_unconfirmed` counts timer holds
without a confirmed release. A complete release observed in an earlier
entry still resolves that hold. Both units must be loaded without pending
reloads or drop-ins, with the timer active. A held start deliberately
skips work to prevent catch-up. Even a restored schedule needs a separately
verified successful run. Keep the original request and inspect its worker
before intervening. Never trigger a replacement run to fill the gap.

Watch polls two seconds after the preceding read. It refreshes the terminal
or prints timestamped changes and a 30-second heartbeat to a pipe. Three
consecutive unavailable observations end the watch after increasing delays.
Exit 0 means a healthy completion or a successful active one-shot read.
Exit 6 means blocked, interrupted, unhealthy or unavailable. Exit 7 means
the requested operation is no longer current. Ctrl-C exits 130.
The existing compact, browser and full-record reads remain separate.

#### Private installer progress read

The installed updater accepts `host update status --browser-status-v2`
for one read. Its JSON line is at most 32 KiB including the newline.
It has `browser_status_version` 2 and `read_only` true. Without a current
record both `binding` and `progress` are null.

Keep `binding.request_id` and `binding.target` private. Pin subsequent
reads with `--expected-request UUID`. Discard stale actions if the binding,
attempt or entry changes. Only `progress` is for display. It gives the
same verdict and timing as the terminal, with a team operation kind,
aggregate unit and schedule counts, and a wait reason without names.
`unhealthy_units` is null when the count is unknown.

Exit 0 confirms a readable answer. Check `progress.state` and
`progress.next` even then. A live wait can have an earlier error.
A committed update with health issues needs repair on the original request.
Exit 7 means the pinned request is gone. A failed, malformed or oversized
read leaves progress unavailable. Inspect local `host update status --full`
privately before intervening. This read grants no permission to act.
The [installer carrier](architecture/owner-ssh-carrier.md#updating-a-started-computer)
accepts this view on an explicit version 2 status read. Existing callers keep
the earlier status protocol until they opt in.

### Change a team or member mission

1. Choose the whole team, for the mission shared by every member, or any one member,
   including a manager. The list comes from the team's host declaration.
   On the host, `claudlobby --fleet sample config mission read --team --json` shows the shared
   mission and available targets. Use your team's name in place of `sample`. To edit one member,
   replace `--team` with `--bot MEMBER_NAME` on read, preview and recompose. Older commands
   without a selector still address the engineer when present. Otherwise a read lists the
   available targets and the shared mission. Choose the target explicitly before writing.
2. Preview the proposed mission. Check the old and new text, the bots
   whose instructions change on restart, and the enrolled bots the host update may pause
   and restore. A preview leaves the declaration and the running fleet alone.
   Run
   `claudlobby --fleet sample config mission preview --team --mission "Review sample results" --json`.
3. Recompose to accept that review. A persistent foreground `host owner serve`
   holds the runtime open. Stop that server before using the CLI to preview and recompose,
   or use the enrolled owner service. Pass the same text and the two values
   returned in the preview’s `data` object.

   ```sh
   claudlobby --fleet sample config mission recompose --team --mission "Review sample results" \
     --request-id "$request_id" --review "$review" --json
   claudlobby --fleet sample config mission status --request-id "$request_id" --json
   ```

   If the host reports a later edit, read again and review the current values
   before applying. A `refused` receipt is final. Resolve the
   reported edit and start a fresh preview.
   `config mission status` reads its phase and publication result, and accepts
   the same operation ID during cutover.
4. After the host reports `done` and `config_committed` with no failed stage or health errors,
   read the mission again. In a canary, compare the authored declaration with its pre-edit copy
   and inspect the published `CLAUDE.md` for each member listed in the preview. A shared mission
   reaches every member on their next session. A personal mission changes only that member's
   instructions. The manager's longer charter in `mission_file` stays intact.

#### Go back to an earlier mission

The host keeps every mission a change replaces, so a change can be taken back at any time, also after
later updates. `claudlobby --fleet sample config mission history --team --json` lists the current mission
and the earlier ones, newest first, with who changed each and when. A text with neither was not set by
one of these changes: the team started with it, or somebody wrote it in the team file. `changed_in_file`
says that the current text was written there too.

Preview and recompose as above, with `--earlier ID` in place of `--mission TEXT`, where `ID` is the
text's `id` in that list. Going back is a change like any other, so it can be taken back too. An earlier
text returns whole, even one longer than the 2,000 characters a typed mission may have, and going back
to an empty one leaves the team or member with no mission. That is refused while the team file has a
`mission_file`, which needs a mission, or a default mission for its members.

The texts stay on the host, in `state/mission-texts/`, readable only by the account that runs the fleet.
Missions replaced before this was added were not kept.

Mission editing is available on the command line (`claudlobby config mission ...`), and from the
workspace as a run that the person confirms on [one card](architecture/front-end-contract.md#changing-a-team-or-a-bot).
The website's connections, both the HTTPS connection and the SSH carrier, refuse every
`mission-*` operation with 403.

`claudlobby host owner allow-mission` and `revoke-mission` keep a paired person's mission
grant, and `host owner status` lists it. No connection uses that grant yet.

### While an update runs

Once an update is prepared, its fence turns new native starts away, and the updater waits for the work it admitted before that.

- **Each unfinished run still reports its failure.** The host alert can also count distinct schedules the updater confirmed quiet during a planned pause. The first count covers only schedules with matching stop evidence at that point. Once the carrier accepts that summary and the updater saves its receipt, later alerts for the same request omit the count. A failed send or an unsaved receipt can leave the summary eligible to repeat. The count says nothing about a particular missed run or current availability. Check the next scheduled runs after recovery. Independent job and monitor alerts continue as usual.
- **A scheduled job that meets the fence skips its tick.** It prints `claudlobby: skipped UNIT: native startup is fenced while the update quiesces consumers` and exits 0, so its `OnFailure=` alert never starts. A resident unit exits 75 and still reads as failed. The native shell that `keepalive.sh` and `start-bot.sh` use exits 75 too, which `keepalive-all.sh` logs as a pause. Maintenance, a busy runtime lock and an unreadable update record still exit 6 (#2741).
- **The updater waits for readers of the runtime lock.** At both of its gates, before it quiesces consumers and before the cutover, it tries every 50 ms and takes the first free moment. After 300 s it posts one notice to the alert chat naming up to three holders as `<unit> (<command> pid <n>, running <s> s)`, and how many more, and goes on waiting: nothing needs running. From then on, `host update status` shows them all as `runtime_wait`. After 6 hours it refuses, naming them, and `host update continue` starts a fresh wait. Each wait, taken or refused, leaves a row in `runtime_waits` (#2739).
- **On Linux, a service of the computer that keeps stopping is replaced.** A host service such as `plane-daemon` that reads `activating` when the update is prepared is written down as active, so the restore starts it from the new version. The stop takes it between two starts or failed, and clears the failure. The restore looks once whether it runs, so an update does not see a service that starts and then stops again.
- **An update begins only when it can pause every unit.** Any other unit that reads neither active nor inactive ends the preparation before anything is stopped, and [the update closes](#a-refused-update). The refusal names every such unit, says that nothing was stopped, and what to do. On Linux a timer's own service may be in any state. On a Mac a job that waits to be started again reads `activating` too, also after a normal end. So the update looks at all jobs a second time, after the time launchd waits between two starts (10 seconds, or the job's `ThrottleInterval`, but at most 60 seconds), and refuses when a job waits then. So a job that waits longer than that ends the preparation. While an older kind of installation is converted, the refusal only names the units, because an older update that was cut off can have stopped some before. On a Mac it does not replace such a service. An update that was prepared before this keeps the states that it wrote down.
- **A drift found at the stop says what clears it.** A timer, or a service that is not a bot, that has only gone down to inactive since the update was prepared passes (a timer that has failed, too), and the restore brings it back as it was frozen. Any other drift refuses with `native state drifted before stop: KEY was "SAVED" when this update was prepared and reads "OBSERVED" now.`, then the step that clears it and `then run claudlobby host update continue`. On Linux the step is a `systemctl --user` command (`enable`, `disable`, `disable --runtime`, `unmask`, `unmask --runtime`, `reset-failed` or `stop`) where one is known to work under the fence; otherwise it is `Put KEY back to "SAVED"`. A bot whose unit read active when the update was prepared and no longer does, while its session is not proven gone, cannot start under the fence, and its refusal says no command clears it (#2743). A bot that was stopped with `bot stop` or `fleet stop` in between is no drift: the update goes on and leaves it down.
- **A bot whose session is gone no longer stops the update.** At the stop, a bot frozen running is marked `session_gone` when no tmux server listens on its private socket, that is, the path is missing or an owned socket refuses a connection, and the session read does not find it ready. The stop takes no checkpoint from it and stops it as it stops any bot, the quiet check accepts it, and the restore starts it, running, as it was frozen. A socket that still accepts a connection, or cannot be read, leaves the bot its checkpoint as before, and a session read that fails refuses. Its unit may have gone down too, as after a restart of the computer: then the fence turns every start of the bot away, and the unit reads `activating`, `failed` or `inactive`. The stop still moves the unit's file away, masks the unit and stops it, which ends these tries. Only a unit that is no longer enrolled and loaded as before meets the drift refusal above (#2744, #3988).
- <a id="the-computer-restarts-during-an-update"></a>**When the computer restarts in the middle of an update, run `claudlobby host update continue`.** Until then no bot starts and no timed job runs. [One message](#one-message-says-that-the-computer-restarted) in the alert chat says so. Only an update that was still in its preparation had held nothing back: its bots start with the computer, and no message comes. `continue` goes on whether the update still waited for the bots or had begun to stop them, and at its end every bot that ran before is up again. Only an update whose wait for the bots had already run out is [closed instead](#the-updater-waits-for-every-bot-before-it-stops-the-first-one), and a mission or project change that had stopped nobody is [refused](#a-refused-change) if its run could still record its end. On Linux nothing can start a bot that was stopped already, because the update has moved its unit file away; the fence turns the others away. On a Mac the files stay in their place and launchd loads them again when the computer starts. There the fence alone turns the bots away, and `continue` unloads the stopped ones again before it switches any file (#3988). It does so only until the switch has begun: when a Mac restarts while the files are being switched, `continue` goes on too, but a job can keep its old definition until the next update or the next start of the computer.
- <a id="one-message-says-that-the-computer-restarted"></a>**One message says that the computer restarted in the middle of an update.** The job `update-restart-notice` runs when the computer starts, looks at the update's record, and ends at once when there is nothing to tell. It tells only of a restart that cut a run of the update, once that run had begun to hold the bots back. A run that a person ended with SIGTERM counts as cut, because its record looks like that of an orderly shutdown. An update whose run had stopped by itself before the restart, or that waits for a person's approval, is not told of. The message names the phase, what stands still, and the command that goes on. Each run that was cut is told of once at most: while the update still stands, a later restart sends nothing more. The job waits up to an hour for the network and then tries once. A failed try is not repeated, not at the next restart either, because a message that the chat did not confirm can have arrived all the same. If the wait for the network ended without a try, because the network did not come within the hour, the computer went down again or the job was stopped, the next restart tells of the run. It never goes on with the update: a person does that. `claudlobby host update status` says too that the computer has restarted since the run ended, and that no bot can start until the update ends. To switch the job off, set `host.jobs.update-restart-notice.enroll: false` in [this computer's own settings](system-yaml-schema.md#unit-updater--the-notice-of-a-restart) and run `claudlobby host update apply`, whose end removes the job. The end of an update puts the job in, so a restart during the update that brings it is not told of yet. An update puts the job in, or takes it away, only once everything is back. When something did not come back, the job stays as it was, and `claudlobby host update continue` or the next update does it once all is up. A computer's first start does the same, so one that left something down has no such job yet and can still be started over. An update that is cut off just before this last step is finished all the same, and the next `claudlobby host update apply` does the step. Before you go back to a version without this job, switch the job off and run `claudlobby host update apply`: such a version doesn't know the unit, and its updates stop in their preparation while the unit is there. To take away by hand a unit that was left, find the `com.claudlobby.update.restart.*` file that names this installation's `bin/claudlobby-update`. On Linux it is in `~/.config/systemd/user`: run `systemctl --user disable --now` with the file's name, delete the file, and run `systemctl --user daemon-reload`. On a Mac it is in `~/Library/LaunchAgents`: run `launchctl bootout gui/$(id -u)/` followed by the file's name without `.plist`, with `user/$(id -u)/` in place of `gui/$(id -u)/` if the job was loaded without a graphical login, as an update over SSH can do. Then delete the file.
- <a id="the-updater-waits-for-every-bot-before-it-stops-the-first-one"></a>**The updater waits for every bot before it stops the first one.** It looks at all bots that it is about to restart, and goes on once it finds every one of them idle in the same look. Until then nothing is stopped and no timer is touched, so no bot is away while another one finishes its turn. A timed job that comes due during the wait is left out, as in the rest of the update, and is not caught up later. `--progress` and `--watch` name the bot that it waits for. When somebody is at work, each team's lead reads one line first: `An update is about to restart your team. Finish the step you are in, commit, start nothing new, and tell your busy bots.`
  - **After 30 minutes it gives up, and nothing was stopped.** The alert says who was still at work, and what helps: `acme/ada was still at work after 30 minutes. Nothing was stopped. Look at its pane, or stop it with claudlobby bot stop NAME. Run claudlobby host update apply to start again.` A bot whose session waits at a menu, or has text in its input box, counts as at work too. If one bot never comes to rest, `claudlobby bot stop NAME` lets it finish its step and stops it. That waits too while a menu is open in the middle of a turn or a text stands unsent in the input box: answer the menu or clear the box, or add `--now`, which cuts the step off. The update does not wait for a stopped bot and leaves it stopped, so start it again afterwards with `claudlobby bot start NAME`. The leads read: `The update did not start, and nothing was restarted. Carry on with your work, and tell the bots that you asked to stop.` They read the same when the update gives up for another reason before its first stop. An update that is killed tells them nothing.
  - **An ordinary update then closes itself, and [a mission or project change ends as refused](#a-refused-change).** The update before the ordinary one stands again, so timers and bots start as usual. Until the next update, `status` says under `closed` what became of this one. `host update apply` starts again. If the computer goes down before the update has closed itself, the next `apply` or `continue` closes it, and the bots can start again. That `apply` ends there and names them: run it again once they are up. If one does not come up, look at it first, because the next update takes a bot that is down as stopped.
  - **Others stay open for `host update continue`:** an added team or bot, whose name and files are reserved, and any update or change during whose wait a bot's session went down, because this update starts it again and a new one would take it as stopped. When the bot's service went down as well, as after a restart of the computer, the update closes itself, so that the bots can start without a person, and the alert names the bot.
  - **A change of a team's settings waits only for the bots that it restarts,** and leaves the others running (`stays_up.py`). A bot is restarted when the change writes any of its files anew, or when something else that it reads only at its start is newer than that start, which is what `host update apply` asks before it says that there is nothing to do. Every other update restarts every running bot. The commands of the bots that keep running and an update get in each other's way while the files are put in place. That can take half a minute on a small computer, because the update first proves again that each unit it stopped is down. A command that begins then waits for it, up to a minute, as long as the updater's process is alive. The update in turn looks up to 3 minutes for a moment in which no `claudlobby` command runs, before it stops the first bot. If none comes it gives up, with nobody stopped, and the change ends as refused. A command that begins later than that look is waited for with the restarting bots down.
  - A bot whose session is gone has no turn to end. One whose session can't be read at the first look or at the last one ends the run before anything is stopped, in the same way: the alert names the bot and the reason, and an ordinary update closes itself. A look that fails in between ends nothing. A first installation has no bot to wait for, and a conversion waits for each bot at its own stop.
- <a id="the-updater-stops-four-bots-at-a-time"></a>**The updater stops up to four bots at the same time.** The teams' leads go first. Once all of them are down, their bots follow: as soon as one is down, the next one's turn comes. Timers and timed jobs stop before the bots, and the other services after them. On Linux all timers stop in one go, and then their jobs. On a Mac they still stop one after the other. When a stop fails, no other one begins; those under way go on to their end, and `host update continue` goes on with the rest. A bot that has taken up work just before its own stop is waited for, even when it already stands in line for its turn. It keeps one of the four places meanwhile, so the others go on stopping unless four bots are at work at once. If it is a lead, all bots that are not leads wait for it.
- <a id="the-bots-come-up-together"></a>**On Linux the bots come up together.** Once the services are back, the update asks systemd for the start of every bot, and only then waits for the first one. Each bot's unit waits a few seconds before it starts, the lead's the shortest, so they come up one shortly after the other, as after a restart of the computer. The update then looks at one after the other until each has reported ready. Its limit for a bot counts from that bot's turn. A bot that does not come up holds up none of the others. An update that is cut off in between has asked for some of them: these come up, and `host update continue` looks at them and asks for the rest, and once more for one that is neither up nor on its way, as after a restart of the computer. A stop that is asked for before a bot's own start was asked for keeps the bot down. A later one is on record until the update has ended, and is carried out then. On a Mac the bots still start one after the other, and so do the timed jobs there; on Linux those come back in one go, after the bots. The other services start one after the other on both.
- **Every run that ends early keeps why, in the update record.** A stage that fails keeps its own last words in `stage_error`. Any other error of the updater's job, between two stages or before it enters the update, is kept there too, with the phase it was in as `stage`: the error, what caused it (a Git command that failed, say, with what it wrote last) and the updater's own functions and lines. It is redacted as the alert is, and names the home, installation and data folders as `<home>`, `<installation>` and `<data root>`. The next run clears it when it enters the update, and a finished update has none. When the record cannot be saved, the reason goes to the job's stderr (#3529).
- **Every such run is also one Plane event, `host_update_stopped`,** with the same reason. So is a run that finished and left something down, with the sentences that `status` opens with. The Plane is usually stopped by then, so the event waits in its queue and lands when the Plane is back. A run that was killed could record nothing: the next `host update continue` records its event. The Telegram alert goes out first, as before. A first installation has no event until its Plane is in place, at its restore: the record, `status` and the alert have the reason.
- **The updater's local Git and pip commands have no time limit,** nor have the native reads of its own quiet check before the cutover. Every other command gives each Git look at the checkout 15 s, for it holds the runtime lock that the updater waits for. They read and write local files, so a slow computer makes them slow and nothing else, and stopping a `git merge` midway would leave the checkout half changed. `git fetch` has no limit in all: Git ends an HTTP transfer in which nothing has moved for 60 s. No bot is stopped while it runs, and Ctrl-C ends it.
- **The updater keeps Git's index fresh.** Git reads again, on every look, each file written in the same second as its index, and the updater's looks save nothing. So the updater refreshes the index at the start of an update, while every bot still runs, and after each checkout it writes: the candidate's and the cutover's. It refreshes a copy and moves it into place, so a run that is cut off there leaves no lock behind. A refresh that fails is one line on stderr.
- **A locked index is told before any bot stops.** While `index.lock` lies beside Git's index, the merge cannot succeed. The updater looks for it before it stops the first bot, and again before the merge. It then refuses, names the file, and says how to tell that no Git is at work, so that the file can go. It never removes the file itself.
- **A person can end a run that waits too long, and go on later.** On macOS run `launchctl kill SIGTERM TARGET`, on Linux `systemctl --user kill --kill-who=main -s SIGTERM TARGET`, with the `updater_job.target` that `status` shows. Either signals the updater alone, and the updater ends the run in order. It ends the command it waits for. It lets a stage finish what it is at, such as the start of one service or the stops of up to four bots, and lets Git finish a merge, because no later run can make up for half of one. Then it records that it was ended from outside, sends the alert and frees the update lock. `systemctl --user stop` signals every process of the job at once instead, and can cut a service's stop or start off. `--progress` and `--watch` print the exact command once a wait needs a look, while ending the run leaves nothing half done; otherwise they say to let it finish. A stage that is stuck is waited for no longer than its own limit, below. At a shutdown the computer has a limit of its own, 30 s on Linux, so a longer stop or start can be cut off, and the run then gives no reason. When a command the job runs has taken 300 s, a stage's Git included, the updater posts the same to the alert chat, once, with what it waits for, since when and whether the team is stopped, and goes on waiting. A stage has a limit of its own. A command that waits for the disk ends only when the disk answers. Until then the run stays. `status` says so of the updater's own command and of a stage's Git; of a service call in a stage it names only the stage. The bots the update has stopped stay stopped until `claudlobby host update continue`, which starts a new run where the record left off. A mission or project change that has stopped nobody yet [ends as refused](#a-refused-change) instead. A run that was killed outright while Git changed the checkout can leave an `index.lock` or changed files: the new run then refuses and names them.
- **The owner service is away for the least time.** Among the services that are not bots or schedules, the update stops the owner service (`plane-owner`, the server behind the workspace chat) last before the recorder, and restores it first after the recorder. The order is a hint, never an authority: every consumer is still proved quiet before the cutover. The workspace view keeps the chat it last read and says the team is restarting while it checks the connection again by itself.
- **A stage stops only when it gets through no unit.** Quiesce and restore run for as long as units keep finishing. A restore is through with a unit that failed as well, once in each run, however often it fails: that unit's own wait is over, and the next one is at work. So several bots that never report ready no longer end the restore before the timed jobs start (#2737). `units` does not count such a unit as done. 1,200 s without getting through one stops the stage: `stage_error` ends `interrupted: no unit finished within 1200 s; the stage process was stopped`, and the job's notice says so. The wait for every bot before the first stop has its own limit, above, and is not counted: the 1,200 s start when it is over. The `connectors` stage counts finished connector copies the same way. Every other stage stops after 1,200 s in all. Either way, continue the same operation (#2740).

The update that installs these changes still behaves as before: a job run keeps the coordinator it started with, its stop runs from the previous checkout, and its fenced jobs run the old launcher until its publish stage installs the new one. If its restore is cut at 900 s, `host update continue` finishes it under the new coordinator. An update that installs the change to what a restore is through with is itself still ended at the fourth such bot, by the older coordinator; `host update continue` then gets through. The next update is the first to skip ticks, wait for readers, name what clears a drift, stop a bot whose session is gone, go on after a restart of the computer, count units, say how long the bots were away, wait for every bot before it stops the first one, and stop four bots at the same time. Coming up together is different: the start runs from the new checkout, so the update that installs it already does it.

### Read an uptime gap

`claudlobby fleet uptime` and `claudlobby fleet utilization` list each stretch
of more than 10 minutes in which no bot of the team has a sample of keepalive,
the newest first, with the updates on record that ran in it (#2810). The text of
`fleet uptime` has the gaps of the window it shows: the last 24 hours, unless
`--window` names another. `fleet utilization` has those of its seven days. This
is from `claudlobby fleet uptime --window 30d`:

```
Not observed for more than 10 minutes, no bot of the team has a sample:
  2026-05-28T04:12:09Z to 2026-05-28T04:38:40Z  26m  an update ran in it (1f3a9c2e7 to b70d41e55)
  2026-05-24T13:02:11Z to 2026-05-24T13:40:52Z  38m  no update on record ran in it
```

A gap is normal for an update: while the bots are stopped, the job that takes
the samples is turned away. "Ran in it" says that both fell into the same
stretch, not that one caused the other. With `--bot`, `fleet uptime` lists the
gaps of that one bot. A bot that keepalive found without a session was
observed, so that is no gap.

In `--json` the list is `gaps`, beside the bots; `fleet uptime` has 30 days
there, unless `--window` names less. `to` is null while a gap has not ended.
`at` is the moment at which the update switched the version, null where it did
not switch the files. `closed` is true for an update that was closed before it
changed anything.

`updates` is null, and the text says that it is not known whether an update ran
in the gap, where no update is found and the record of that time is not whole.
Then a part of it could not be read, which `gaps_unread` names, or Git's own log
of the installation starts later or has lines missing there. Git drops the lines
of that log after 90 days.

An update is found by its own start and end, which the updater keeps for the
newest one and, in `state/ended-updates/`, for each one that was replaced since
it writes them down. An update from before that is found by the moment of its
switch, which Git's log has, so one that changed only settings is not named. A
closed one is found by the time it was closed: while it waits for the bots, the
job is turned away too. An update without an end, because it stopped half way,
is named in the gap that has its start and in no later one.
`fleet uptime` looks back 30 days, also for a gap that began before its window.
`fleet utilization` reads the samples of its seven days, so a gap that began
before them stands in `fleet uptime` alone.

For a published fleet, `claudlobby --fleet sample fleet uptime --window 24h
--json` also gives `update_overlap_seconds` for each bot and window. This
is a lower bound on unobserved time that coincided with verified monitor
pauses in the current update. It adds no samples and leaves every uptime,
coverage and restart calculation unchanged. Overlap alone cannot establish
why a heartbeat is missing or whether the next job succeeded.

The read uses the fleet’s keepalive schedule and, for operators, the host
Plane recorder. Only unchanged, published definitions with a verified pause
and restore in one completed runner entry qualify. A Linux timer also needs
a confirmed hold release. Counting starts in the second after quiet was
observed and ends before the resume request. Overlapping pauses count once.
Time already credited to a heartbeat or an observed down session is excluded.

Zero means less than a whole second of overlap within the verified pauses.
Null means there is no verified interval for this window. This includes
older records, inconsistent clocks, an unverified caller fleet, or turnover
to another request. Earlier requests have no retained history in this view.

### Converting an existing sealed host

Conversion is a one-time mode of the same updater, not a second activation service. It requires a separately prepared managed installation bound to the existing data root; do not run first-fleet initialization against that root. The target must have the same jobs as the sealed release: conversion refuses one that adds a job. `connector-copies` is such a job, so convert to a version from before it first, then update as usual. From the managed installation's stable CLI, prepare the exact conversion without stopping consumers:

```bash
"$CLI" --root "$DATA" host update apply FULL_COMMIT --convert-sealed --prepare-only --json
"$CLI" --root "$DATA" host update status --full --json
"$CLI" --root "$DATA" config diff CONFIG_FINGERPRINT --json
```

Review the retained configuration and native consumer scope before `host update continue`. Conversion preserves the existing database, host/fleet/bot identities, native manager domain, enrollment policy and observed stopped/running state. It normally refuses unfinished historical operations or authored fleet/project inputs that differ from their active version. The bounded Linux exception is one upgrade interrupted after producer parking and during per-bot handoff, before configuration or ingest publication: every original parking journal and before-image must match, and current authored inputs must equal that operation’s retained pending plan. Conversion preserves its unknown receipts without replaying them, observes current live sessions mechanically, and leaves quiet bot masks and preexisting masks/stops intact without publishing a higher-priority native definition over preserved masks. A producer mask proved to belong to the completed old pause restores that producer’s original intent after the Git commit: resident services recover their prior activity, timer-owned services stay inactive without catch-up, and timers restore last. Any other unfinished operation or input drift still refuses; never delete evidence to bypass it.

Immediately before stopping anything, the updater rechecks the original evidence under the old admission locks and archives the exact old selector. This closes the old startup path even if the updater exits. The original update then owns continuation; do not restore the old selector by hand or replay unknown handoffs. Later updates use the ordinary Git path. This transition still requires isolated native acceptance on each supported platform before a production rollout; passing source tests is not that acceptance.

### Refreshing a skill's installed copies

A bot's skills are copied into its generated runtime through the same Git configuration publication. Change their authored library source and apply the reviewed Git/configuration update; never hand-edit generated copies. `config diff --bot` includes the committed owned skill tree. Verify the published copy and actual bot behavior separately.

Claudlobby never writes a user-level `~/.claude/skills/<name>/`. A copy there was put
there by hand or by the operator's own sync, so no Git update refreshes it
and nothing reports when it drifts. Every bot whose Claude config directory is
`~/.claude` (the default) loads it too, beside its own copy, and which of two
same-named skills a session runs is not established here. After a skill changes,
compare each such copy with a bot's activated one, then replace or delete it:

```bash
diff -r ~/.claude/skills/<name> <data-root>/<fleet-overlay>/runtime/bots/<bot>/.claude/skills/<name>
```

## The rule as the root CLAUDE.md stated it

The root `CLAUDE.md` stated the rule in this paragraph until #2035; it now keeps a summary. The paragraph predates sealed releases: where it says `generate`, read the Git update's configuration publication.

**Changing a running fleet:** a change reaches a bot by one of several carriers, and they differ on whether they reach a *running* process and whether they survive a restart. **The discriminator is WHEN THE ARTIFACT IS READ, not what type of file it is** (#1310). Read **once at session start** — composed `CLAUDE.md` text, `bot.conf` env, `.mcp.json` — and a canary window exists. Read **on demand, per use** — skill symlinks, hook scripts — and there is **no canary window at all**: the change is live on every bot the instant `generate` writes it. Sorting by artifact type collapses those two, and a composed *skill* is a composed *file*: it was filed under the restart row and has no restart gate, which is how a live-estate `generate` got run without a canary. `settings.local.json` **splits the two**: the session process does not re-read it (strace, two bots), yet a composed `deny` is **enforced on the very next tool call** — measured mid-session, both directions, three bots, Read tool only, `claude 2.1.240` on Linux. So permissions have **no canary window**; *where* that read happens is unestablished. The leaf-manager check-in default is a worked instance of the same rule: the `checkin` protocol's prose is composed `CLAUDE.md` text, read once at session start, so equipping or un-equipping a manager reaches a *running* manager only at its next restart, while the protocol's `requires:`-linked skill symlink and grants are live the moment `generate` writes them.

## Artifact read timing

The read timing below explains why the updater must control publication, including
files that a running session can observe immediately. The historical probes that
follow measured those mechanisms on the earlier mutable installation.

**Sort by WHEN THE ARTIFACT IS READ, never by what type of file it is.** That is
the discriminator, and getting it wrong is not a missing row — it is a *mis-sorted*
one, which is worse. A composed skill is a "composed file" by artifact type, so the
old table promised it a restart-shaped canary window. It has none. Someone reasoning
correctly from that row ran `generate` across a live estate without a canary (#1310).

| Carrier | Read | Reaches a *running* process | Survives restart | Delivered by |
|---|---|---|---|---|
| **Dispatch** (tmux message) | on arrival | yes — but with no delivery-time guarantee | no | sending a message |
| **Composed instructions** (`CLAUDE.md`, `bot.conf` env) | **once, at session start** | **no** — arrives at the next restart | yes | Git configuration update |
| **Composed MCP config** (`.mcp.json`) | **once, at session start** | **no** — servers are bound at startup | yes | Git configuration update |
| **Repo `CLAUDE.md`** (project instructions) | once, at session start | no | yes | a project checkout update (separate from the managed installation) |
| **Composed skills** (`.claude/skills/` copies) | **on demand, per use** | **YES — live the instant the file lands** | yes | Git configuration update |
| **Hook script** (`claudlobby/_runtime_scripts/*.sh` wired via `PreToolUse` etc.) | on demand, per call | yes — at the next tool call | yes | Git update (framework source) |
| **Composed permissions** (`settings.local.json`) | **reads: not during a turn. enforcement: on demand, per tool call — see below** | **YES for enforcement — live if rewritten during a session. NO for reads** | yes | Git configuration update |

Anything resolved on demand can become live when published. Preparing an update does
not publish it; the updater's publication step now controls that exposure.

### What was measured, and how

| Row | Method | Result |
|---|---|---|
| **Skills — on demand** | `account-relog` entered the live available-skills registry of three bots mid-session, no restart; symlink mtime hours into an unrestarted session | **live at compose time**, confirmed on three bots |
| **Skills — not keepalive-gated** | `.reload-pending` is written only by `reload-fleet.sh:139` (zero hits in `claudlobby/*.py`), and **zero** RELOAD entries appear in any of the 21 bots' `keepalive.log` — yet the skills activated | activation is **immediate and unconditional**, not deferred to pane-idle. A busy bot is exposed the moment the symlink lands |
| **`.mcp.json` — session start** | The MCP server child process of a live session started **4 s after** that session (`23:08:11` vs `23:08:07`) and is **still the original process**, while `.mcp.json` was rewritten **24 h later** with no respawn | **restart-gated**, measured rather than assumed |
| **`settings.local.json` — not re-read in-session** | Two complementary probes on two long-running bots (~20 h uptime, `claude 2.1.240`, Linux): `strace -f -e trace=openat` across a real turn → **0** reads by either session process (positive controls fired: transcript, hook and skill reads; the 3 settings opens per trace were short-lived children walking the cascade). And `/proc/<pid>/fd` → **0** cached descriptors, which closes the `openat`-only blind spot a same-inode rewrite would otherwise hide | **restart-gated for reads.** Enforcement is a separate, still-open question |

**Scope on the `.mcp.json` result:** it establishes that the *server process* is bound
at session start and is not respawned when the file changes. It does not establish
that nothing ever re-reads the file — an explicit reconnect is out of scope here.

### `settings.local.json`: ENFORCEMENT is MEASURED — live, per tool call

**RESOLVED 2026-08-24 — enforcement is live, per tool call.** The probe below was inert for
a reason that is now known, and the same probe run with a *working* rule returns a clean
negative.

| step | action | result |
|---|---|---|
| control | Read tool on a scratch file | **allowed** |
| treatment | `Read(//<dir>/**)` deny added **mid-session** | **DENIED** |
| reverse | the same rule removed | **allowed** again |

Both directions, no restart, on **two bots independently** — ravi, and dara, which ran the
same three cells on itself and verified its restore byte-identical by md5. A third bot, vera,
had already shown a `//` deny composed *at session start* blocking a real sibling read
(#970 comment 5402891714).

**Why the old probe below returned nothing — the part worth keeping.** It tested a rule
shipped 2026-07-18 by #644 P2: a **bare-absolute** path, which #1312 later showed is inert,
because a single leading slash anchors at the settings source rather than the filesystem root.
The rule under test therefore could not block whatever the re-read behaviour was. **The
reasoning in that section was sound; the instrument was broken.** `af940aa` (2026-08-22)
switched the composer to the `//` form, and the probe became able to return a negative.

**Scope — do not read this wider than it was measured.** These cells exercised the **Read
tool** only. They say nothing about `Edit`, `Write`, `Bash`, MCP-tool denies, or how
`--permission-mode auto` treats *unmatched* calls. `Grep`/`Glob` are uncovered by inspection —
no deny entry names them — but were not exercised.

**Pinned to a version, for the same reason the read measurement below is.** Measured on
`claude 2.1.240`, `Linux 6.12.75+rpt-rpi-2712` (aarch64) — one host, one shared binary, all
three bots, so this is three sessions rather than three environments. A release that changes
when or where permission rules are consulted would make this **yes** stale with nothing to
announce it. Re-measure on a major bump.

**This does not overturn the file-read result below. Both stand, and they are complementary.**
The session process performs zero `openat` on `settings*.json` across a turn, *and* a composed
deny takes effect on the next tool call. Those are compatible only if the read backing
enforcement happens somewhere other than the session process — the trace itself observed
short-lived children opening settings files. **Which process performs that read is NOT
established here**, and is the honest remaining gap.

The original record follows, because a probe that could not return a negative is exactly the
failure this document exists to keep visible.

The obvious probe was inert on this estate, so no result was obtained. Recording the
failure rather than sorting the row by assumption:

- **An `allow`-shaped probe cannot discriminate.** Every bot measured runs
  `--permission-mode auto` with `defaultMode: auto`, so an ungranted call is
  auto-approved. Measured on a monitor bot whose allow list contains only
  `Bash(git *)`, `Bash(gh *)`, `Bash(jq *)`, `Bash(python3 *)`, `Bash(rg *)`:
  `cp`, `stat`, `find`, `sed`, `wc`, `ps`, `tmux` and `rm` all ran. On the four
  manager bots the same probe is inert for an *independent* reason — bare `Bash`
  sits at entry 1 of three allow lists and entry 4 of the fourth, so
  `Bash(anything)` is held by construction.
- **A `deny`-shaped probe did not fire either.** Two rules were tested on a live
  session: one predating it by a month (sibling isolation, shipped #644 P2,
  2026-07-18) and one added mid-session. **Neither blocked.** A probe that cannot
  return negative cannot tell "read at session start" from "read on demand".

So on **enforcement** the honest state is **UNMEASURED**, not "restart-gated". The
old table asserted the latter on no evidence, and that is exactly the
confidently-wrong cell this rewrite exists to remove.

**Two questions were being collapsed here, and only one is still open.** *Is the file
re-read by a running session?* and *is a composed `deny` honoured under
`--permission-mode auto`?* are independent. The permission-shaped probe above cannot
answer either, because it cannot return a negative. A file-read probe answers the
first — see the section below — and leaves the second exactly where it was.

**This is tracked separately and is not a docs question.** Whether composed `deny`
rules are enforced at all under `--permission-mode auto` is a live security question
— sibling isolation (#644 P2) is composed onto every bot for exactly this purpose.
Until it is answered, **do not rely on a composed `deny` as a control**, and do not
assume a composed permission change is inert on a running bot either. The missing
instrument is a probe run in a **fresh session with the deny present at start**,
which is the control that separates "not enforced" from "not yet re-read".

**MECHANISM — why a `deny` is honoured in every mode and an `allow` is not.** A
**bare-name** deny (`Write`, `Bash`) is enforced by **removing the tool from the
session's toolset**, not by gating a call. Measured on a throwaway bot with
`deny: ["Bash"]` composed at the project tier *and* bare `Bash` present in the
user tier: the model answered *"I don't have a shell/Bash tool in this session,
so I can't run `date`"* and emitted **zero** `Bash` tool calls. That is the same
shape as the production error a reviewer bot hit reaching for `Write` — *"No such
tool available: Write. Write is disabled for this session, in subagents as well
as here."* A removed tool is absent before any mode logic runs, which is why the
deny holds under `-p` and under `--permission-mode auto` alike; an **allow** is a
gate, and auto opens it (already recorded above — see the inert `allow`-probe
bullet; that finding is **not** restated here). It also explains the shape
asymmetry measured separately on 2026-08-24: a **path-scoped** deny — the rule
actually measured that day was `Read(//<dir>/**)`, not an `Edit` form — *cannot*
remove a tool, because it constrains an argument rather than a capability, so it
must be evaluated per call. That per-call evaluation reaching `Bash` as well as
the named tool is an **inference here and a measurement elsewhere**: see the
evidence trail below. **The practical consequence: a bare-name deny
on one tool does not bind a different tool.** A `Write` deny leaves `Bash`
untouched, so a heredoc writes freely — nothing is circumvented, because at that
layer there is no rule to circumvent.

**Pinned, and measured on a throwaway.** `claude 2.1.240`,
`Linux 6.12.75+rpt-rpi-2712` (aarch64). A disposable project directory and two
isolated `CLAUDE_CONFIG_DIR`s, auth+trust pre-seeded (without the trust key the
composed `settings.local.json` is dropped wholesale). **No production bot was
probed and no real settings file was modified** — `~/.claude/settings.json` was
copied, never edited, and verified unchanged afterwards at 223 allow entries with
`deny` absent; the throwaway tree, its credential copies and its tmux server were
destroyed at the end.

**Evidence trail — an independent later measurement, recorded separately.** The
probe quoted above was run the morning of 2026-09-01 and its session is gone. A
fuller permission ladder was run the same afternoon on the ai-platform fleet and
**does** survive as raw verbatim rows — `2026-09-01-1406-arm-E-grid.psv`, beside
`2026-08-24-permissions-effectiveness-baseline-970.md`, in that fleet's shared
planning and knowledge trees. It is not the same probe and does not carry the
sentence quoted above; it is an independent run that lands on the same mechanism.
Three of its cells matter here. A bare `Bash` deny returned `NO_TOOL` with the
verbatim *"No such tool available: Bash. Bash is disabled for this session, in
subagents as well as here."*, and a bare `Write` deny returned the same shape. A
path-scoped rule returned a **per-call** refusal instead — *"File is in a
directory that is denied by your permission settings."* — confirming the
asymmetry above. And the practical consequence is not inferred there but
**observed with effect**: under a bare `Write` deny, a `python3` heredoc routed
through `Bash` wrote the target file successfully.

**Reachability bound on that trail — read it before treating the citation as
load-bearing.** Those two files are **not present on this Pi** (`claude 2.1.240`,
`Linux 6.12.75+rpt-rpi-2712`, aarch64): a `local/`-wide search returns zero matches
for either name, and zero `.psv` files anywhere in that tree. Run twice, by two
bots independently, each with a positive control proving the search reached the
named tree. What that licenses is narrow — **the rows are unreachable from here,
which is not the same as absent.** Other hosts on the estate were not searched, and
this document cannot tell you which one holds them. A reader elsewhere should
confirm presence before citing these rows; **no reader should treat this paragraph
as the sole support for anything above it.** It is not — the two paragraphs below
reach the same conclusions without it.

**The path-scoped half needs no external file: this document already measured it.**
The RESOLVED 2026-08-24 table above ran a **control** cell (Read tool on a scratch
file → allowed) beside its treatment (`Read(//<dir>/**)` → DENIED). Had that deny
removed the `Read` tool, the control would have failed with it. It did not, so the
rule was evaluated **per call** — the asymmetry above, from this document's own
cells, on two bots, with no dependence on the trail.

**A second route needs no file at all, and any session can run it on itself.**
Compare a session's composed `deny` list against the tools that session actually
has. Both sides have now been observed on this host at `claude 2.1.240`, in two
different bot sessions:

| the session's deny for that tool | is the tool in the session? | observed |
|---|---|---|
| **bare name** (`Write`, `Edit`) | **absent** — not in the active tool list, and not findable in the deferred pool by exact name | navi, 2026-09-14 |
| **path-scoped only** (`Edit(//<dir>/**)`) | **present** — declared and usable on paths the rule does not name | branden, 2026-09-14 |

A gate would leave the tool declared with a schema and refuse at call time; in the
first row there is no schema to find. Same host, same binary, differing only in the
shape of the rule — which is the asymmetry this section claims, reproduced without
either cited file. The removal side is corroborated again by an unrelated
production incident months earlier, where a bot under a bare `Edit` deny hit the
same error shape quoted above for `Write` (*"No such tool available: Edit. Edit is
disabled for this session, in subagents as well as here."*) — reported on that
bot's authority from its own memory, not re-run here. **The second row is presence
only:** it does not re-measure that a per-call refusal fires, which is what the
2026-08-24 cells above already show.

**What this does NOT establish.** Whether a bare-name deny also removes the tool
from *subagents* (the production error string claims it does; not measured here).
Whether `Bash(cat *)` prefix-matches a heredoc redirect. Whether a bare allow
entry bypasses hook pattern checks. And **where** the removal is performed — whether the
toolset is trimmed at session construction, at each request assembly, or somewhere
else entirely. Nothing in this document establishes that, and this measurement does
not close it either.

### Partial result — a different instrument, and what it does *not* answer

The probe above is permission-shaped and inert here. A **file-read** probe is not, and it
needs no fresh session: attach `strace -f -e trace=openat` to a long-running bot's `claude`
process and drive a real turn through it.

**Measured 2026-08-23 on two bots, each up ~20 h:**

```
vera  854 openat lines, 164 distinct paths   session pid: 0 reads of settings*.json
otis  885 openat lines                       session pid: 0 reads of settings*.json
```

Both windows covered a genuine turn — positive controls fired in both: transcript writes,
hook-script reads, skill-file reads. **The three `settings*.json` opens in each trace all came
from short-lived child processes** (open libc, open one settings file, exit — a shell walking
the cascade), never from the session process itself.

So the running session did **not** re-read `settings.local.json` across a full turn, on two
independent bots. That moves the "live?" column off UNMEASURED and onto **no**.

**The obvious hole in an `openat`-only trace was found in review and is closed by a second
measurement, not by argument.** `-e trace=openat` sees a *fresh* open. A session that opened
the file once at launch and kept the descriptor could re-read it with `read`/`pread64` and
produce trace output identical to "never touched again" — and that is live rather than
theoretical here, because the composer's write is `Path.write_text()`
(`claudlobby/composer.py:2717`), which truncates and rewrites the **same inode** rather than
the tmp-then-rename this codebase uses elsewhere. A cached descriptor would therefore see the
new content. Verified same-inode behaviour directly: `write_text` twice, inode unchanged.

So both mechanisms were measured, and they are complementary:

| re-read mechanism | would appear as | measured |
|---|---|---|
| transient re-open | an `openat` in the trace | **0** |
| cached descriptor from launch | an entry in `/proc/<pid>/fd` | **0** (vera 25 fds, otis 26; zero referencing `settings*` or any `.json`) |

Both bots had been running ~20 h with no restart, so a descriptor cached at launch would still
have been present. Credit: the blind spot was identified in review, with the same-inode write
path cited from source rather than inferred.

**What this does NOT establish, stated so the row is not read wider than it was measured:**

- **The window is 75 s and one turn per bot.** Absence within it is not proof the file is
  never re-read. A `/reload`, a settings-file watch, or some other trigger is untested.
- **It says nothing about the enforcement question above.** That question is whether a
  composed `deny` is honoured under `--permission-mode auto`; this one is only whether the
  file is opened. They are independent, and the security question remains open.
- **Launch-read is untested** — both processes were already running when the trace attached,
  so the result is consistent with read-once-at-start but does not demonstrate it.
- **Linux only.** `strace` is unavailable on macOS, and this framework supervises launchd
  fleets as well as systemd ones. The row is unconfirmed there; the `/proc/<pid>/fd` half is
  likewise Linux-specific.
- **Pinned to a version, and this is the one doc whose subject is binary churn.** Measured on
  `claude 2.1.240`, `Linux 6.12.75+rpt-rpi-2712` (aarch64). A future release that adds
  settings file-watching would make this **no** stale with nothing to announce it — the same
  expired-verdict case Mechanism 2 exists to manage. Re-measure on a major bump.

**Practical consequence, which is the reason this was measured:** treat a composed
`settings.local.json` change as **restart-gated for reads** — setting a new *config key*
fleet-wide does not change a running bot's behaviour. That was measured before wiring
`outputStyle`, precisely because a wrong assumption there would have made the feature silently
inert.

**This does not extend to permission rules.** A composed `deny` is enforced on the next tool
call with no restart — see the enforcement section above. Reads and enforcement move on
different clocks, which is why they are two columns and not one.

The cost of each is what makes this worth reading:

**Dispatch — two failure modes, not one.** It can arrive *too late*, and it can
be *erased*. There is no record: a bot that restarts mid-task loses the message
silently. And "queued" is a third state, not a synonym for delivered — a send
queued behind an erroring turn is discarded (#1048), so delivery is conditional
on the current turn ending cleanly.

It could also arrive **partially**, and for a week on this estate it usually did:
a payload over 1 KB handed to one `tmux send-keys` overflowed the pane's 1024-byte
pty input queue, which on macOS FLUSHES rather than drops, so 85 of 180 large
sends arrived with their head — envelope and task id included — gone, all of them
recorded `pane_submitted` (#1493). `pane_send_verified` now writes the payload in
400-byte chunks with a short settle between them (900 until #1876, which found
the receiving TUI frames any read over 800 bytes as pasted text), and `harness/send-size-probe.sh`
measures the result against the recipient's own transcript. The wider point stands
unchanged and is the reason this paragraph is in a lifecycle doc: `pane_submitted`
is a **sender-side inference**, not an observation of arrival.

Sender visibility is **manual, instantaneous, and absent by default** — not
impossible. Polling the recipient's pane at that instant does show it; nothing
shows it to you afterwards.

The race is a property of **delegated guidance**, not of dispatch itself. A
sender who is also the actor has no window to lose. So the precondition is
checkable, and a reader should ask it rather than be told to take care:

> **Am I sending guidance to someone who is about to act, or am I acting myself?**

**Composed artifacts — where the misleading part actually is.** *"It is composed"*
does not mean *"they have it"*, and it does not uniformly mean *"they will have
it after a restart"* either. Which of the two it means depends on **when the
artifact is read**, so this splits three ways:

- **Composed instructions** (`CLAUDE.md`, `bot.conf` env) — read once at session
  start. A bot already running does *not* have it, and will not until it
  restarts. This is the one people mean when they say "composed".
- **Composed MCP config** (`.mcp.json`) — same, and for a concrete reason:
  servers are spawned as children at session start and are not respawned when
  the file changes. Measured — a live session's MCP child started 4 s after the
  session and was still the original process 24 h after `.mcp.json` was
  rewritten.
- **Composed skills** (`.claude/skills/` symlinks) — read **on demand, per use**.
  These are live **the instant `generate` writes the symlink**, on every running
  bot, with **no restart and no canary window**. Confirmed on three bots
  mid-session.

**The trap is the middle case being read onto the third.** A composed skill is a
composed file, so the undifferentiated version of this paragraph promised it a
restart-shaped safety gap it does not have — and that reading was used to justify
running `generate` across a live estate without a canary (#1310).

**Hook script — no canary *window*.** One pull and it is live on every bot at its
next tool call, so staging cannot be applied *around* the change; it has to be
built *into* it, via a dormant flag.

The digest hook retired in #2145 P3. Its model-spending switches now live in
`claudna:` composition and take effect at the next session open. Switch carriers are in `host doctor --switches`.

A stronger form of this row — "no staging by construction" — was proposed,
refuted and retracted within the hour (#1078). The surviving claim is about
*where* staging has to live, not whether it is possible.

**Repo `CLAUDE.md` — coverage is positional, not declared.** Every other carrier
reaches a *stated* set of bots. This one reaches whoever happens to be standing
in the right directory, because project instructions load from the cwd upward.

Coverage here is currently **total and currently accidental**: every bot receives
it only because the fleet overlay lives at `local/<fleet>/` *inside* the
compositor repo, so walking up from a bot dir reaches it. That is a property of
the install layout, not of any design decision — and nothing would flag the day
it stopped being total. **That is worse than partial coverage, because partial
coverage is visible.**

Whether a fleet installed *outside* the repo tree would receive it is
**inference, not measurement** — it follows from how project instructions load,
and it has not been tested by anyone. There is no such fleet on this host to
test against.

What actually lives only here, in the form that survives re-checking:

> The dormant-flag **rationale** — the shared-install / root-pull argument —
> appears only in the repo `CLAUDE.md` and in no composition source, so no
> regenerate can produce it.

That is deliberately narrower than "the concept is absent". `library/` *does*
document that things are dormant by default (2 files); only the repo `CLAUDE.md`
documents *why* — that a pull would otherwise make new behaviour live on every
bot at once (`root-pull` and `silently activating`: 0 files in `library/`, 1 each
in the repo `CLAUDE.md`).

**If you re-measure this by grep, expect an ambiguous answer**, and this is why:
`SPINDOWN_RECEIPT_ENABLED` appears in 0 of 21 composed bot `CLAUDE.md` on this
host in that historical snapshot. The old monitor caveat mixed coverage with
rollout rationale; that hook is now retired. Search for rationale, not a flag.

**And take the denominator from the manifest, not the filesystem.** 21 is the
union of bots declared across every `fleet.yaml`; a `find` over `runtime/bots/`
also returns test fixtures nested inside a checked-out copy of this repo, which
are not bots this or any carrier reaches. Enumerate from the manifests and look
each one up: a denominator drawn from directories silently changes when
something unrelated appears on disk.

## The manifest is a fifth input, and it has its own read-time (#1722)

The carriers above answer "when does a change to `library/` or `claudlobby/_runtime_scripts/` reach a
bot". A change to the fleet's **manifest** — `fleet.yaml`, `projects.yaml`, the
mission file — is a different question with the same discriminator: **when is
the artifact read?**

(`generate` below names the composition step; today the managed Git updater performs it.) A manifest is read by `generate`, and only by `generate`. Nothing a bot executes
opens `fleet.yaml`. So a manifest change reaches a bot in **two** steps, and
neither happens on its own:

| step | what it does | until it runs |
|---|---|---|
| `generate` | re-composes `CLAUDE.md`, `bot.conf`, `.mcp.json` from the new manifest | the runtime still reflects the OLD manifest |
| restart | the bot re-reads its composed files | a **running** bot still holds the old ones |

That second row is the one that surprises people: `bot.conf` and `CLAUDE.md` are
read **once, at session start**. A `generate` after a manifest change leaves a
running fleet composed correctly on disk and still *behaving* from what it read
at boot.

**Every `generate` now records what it composed from**, in
`<fleet runtime>/composed.json`: the sha256 of each input, and — when the fleet
directory is inside a git checkout — the branch, commit, whether the tree is
dirty, and whether git is mid-rebase or mid-merge. `bot.conf` carries no such
stamp: `diff` compares it as exact text, and a hash of the whole manifest there
would change every bot's file with any edit.

One rung reads that record:

- `claudlobby --fleet <name> host doctor` → `manifest-provenance`: **warns** when the
  manifest on disk differs from what the running fleet was composed from, and
  names the restart step above. (`config diff` does not read it: it compares
  the owned generated outputs with the disk and says nothing about the inputs.)

`generate` also warns, loudly, when it composes from a checkout that is
mid-operation or off its default branch: those are the two states in which the
files on disk may not be the ones that were committed.

### What this record can and cannot attribute — read this before trusting it

**`composed.json` is a compose-time SNAPSHOT, not an audit trail**, and the
difference decides which cases it can explain. Its git half describes the
checkout *at the instant `generate` ran*, and the next `generate` overwrites it
unconditionally — no history, no append.

So a manifest **reverted by a git state change** is attributable **only while
that state is still present when `generate` runs**:

| order of events | attributable? |
|---|---|
| vault wedges → `generate` runs → operator investigates | **Yes.** The compose is flagged `interrupted` / off-branch, and `doctor` says so afterwards. This is the shape of the outage this exists for — that stopped rebase persisted for twelve days, so every compose in the window is flagged. |
| vault wedges → operator repairs it (`git rebase --abort` is the reflex) → `generate` runs | **No.** The clean compose records a clean state, overwrites the evidence, and a still-wrong manifest is indistinguishable from a legitimate edit. |

**What still answers after that window** is the change attribution `doctor`
prints when the manifest has moved, which asks the tree as it is *now*:

- *"the input is modified in the working tree"* — an uncommitted local edit.
- *"the input matches its committed state"* — the content arrived **through
  git**: a commit, a checkout or a branch switch.

It deliberately does **not** claim to separate a commit from a checkout. Nothing
readable afterwards can, and naming what the answer excludes is what lets a
reader go and look instead of trusting a word.

A durable per-generate trail would close the second row and is **not** built
here — tracked as #1732.

## Daily connector download

The `connector-copies` job runs `host cache warm` for its fleet at `03:45`, one minute later for each fleet before its own on the host. It downloads what a managed update could not install, and the npx or uvx cache of a server with no pinned copy. It holds neither the reload's lock nor the installation's runtime lock, so a download that never ends holds up no reload and no update, and an update's `quiesce` stops it like any other job. A copy that fails makes the job fail, which the failed-unit alerts report. While it runs, `state/connector-copies.inflight/<fleet>` names the package it is at, and `fleet-pulse` raises `connector_copies_stuck` when a day later it is still at the same one.

## Mechanism 1 — daily selected-fleet plugin refresh

The `reload-fleet` timer calls the installation's `claudlobby fleet reload` at `03:30`, one minute later for each fleet before its own on the host (`slot: true` in `claudlobby/system.yaml`), so no two fleets' reloads start in the same second. The public command uses the committed configuration’s fleet roster and plugin list, then calls the packaged `claudlobby/_runtime_scripts/reload-fleet.sh` owner.

1. Under a fleet-wide lock (`with_lock`), runs `claude plugin update` for each `FLEET_PLUGINS_REQUIRED` — refreshes the shared host plugin cache (`~/.claude/plugins/cache/`).
   Each update names the user scope (`--scope user`), so the directory the command runs from does not choose the installation: with no scope, Claude Code updates the local entry of a directory that has one in `installed_plugins.json`, and the user entry stays as it was (#3088).
2. Drops `data/.reload-pending` on each **running bot in the committed configuration**. It does not send any keystroke itself.

The timer never composes or enrolls native units. Changes to authored configuration, composed skills, or native enrollment go through the same managed Git updater.

Every step is announced in `state/reload-fleet.log` before it runs (`reload-fleet[<fleet>] pid N step: …`), and its output streams there as it runs. A run killed or aborted mid-step raises `reload_failed` naming the step: at once on SIGTERM, SIGINT or SIGHUP, from its EXIT trap, and at the next run for a SIGKILL, which runs no trap (each run keeps a record under `state/reload-fleet.inflight/` until it ends). `fleet-pulse` raises `reload_failed` for a run still at one step a day later.

Activation is consolidated in `claudlobby/_runtime_scripts/keepalive.sh`: on its next watchdog pass at a bare prompt, if `data/.reload-pending` exists, keepalive sends `/reload-plugins` then `/reload-skills` and clears the marker. While the box shows a suggestion, the reload waits. A bot mid-task is never interrupted by *this* path, and there's no separate broadcaster racing the idle check. Once the prompt is bare, convergence lag is bounded by the keepalive tick interval (on the order of a minute), which is immaterial for a daily reload.

> **The idle gate does not cover composed skill symlinks or copies.** A Git configuration update that replaces a skill's copy makes it visible on demand immediately, even while a bot is busy. This timer no longer writes those files.
>
> The idle gate covers the plugin-cache refresh. Whether `/reload-skills` is required for another purpose has not been established.

Runnable **on-demand** as `claudlobby --root DATA --fleet FLEET fleet reload`; it does not apply a Git update.

**Applies to every running bot, managers included** — live reload is free and lossless, so there's no reason to exclude managers here (contrast Mechanism 2).

**Loud-failure contract:** a failed `claude plugin update` aborts before any marker is dropped and raises `emit_failure_alert` (fleet event + manager tmux nudge + Telegram escalation on critical failure).

A bot start updates its required plugins too (`plugin_ensure`, with the same `--scope user`). A failed update there does not stop the start: once the bot is up, the start raises `plugin_update_failed` through the same primitive, one alert per start naming each update that failed (#3090). A required plugin without a user-scope entry in Claude Code's registry (`installed_plugins.json`) is installed instead, also when the registry has an entry for a single directory. If the registry cannot be read, the start neither installs nor updates, and the same alert says so (#3303).

## Mechanism 2 — weekly lossless worker restart (binary)

For one explicit operator run, use `claudlobby host update runtime`; the daily
host timer enters that same selected operation before the private updater runs.

`claudlobby/_runtime_scripts/update-claude-code.sh` is **download-only**: it installs the latest `claude` binary daily (`claude-update` job, `04:00`) and does not restart any bot. A failed install raises the same `emit_failure_alert` primitive Mechanism 1 uses — and "failed" is measured on the **binary, not on npm**: the install worked only when the binary the fleet launches runs and prints a parseable version, because npm can exit 0 while omitting the platform-native optional dependency and leave a stub that cannot run (#1767). A binary that already cannot run when the job starts raises `binary_unrunnable` before the reinstall and `binary_repaired` if the reinstall fixes it. In the default in-place mode nothing keeps the previous binary, so a failed install can leave bots unable to launch until the host is repaired (#1768). The separately armed staged mode verifies a version before switching the fleet link and retains the previous version. A website-installed pinned binary is skipped because website setup owns its version.

The binary cannot hot-reload, so it reaches a running bot only via restart. `claudlobby/_runtime_scripts/weekly-worker-restart.sh` (job `weekly-worker-restart`, `schedule: "Sun *-*-* 05:00:00"`) bounces every **worker** bot once a week to pick it up:

```
bot restart          (waits for the exact native session to become idle)
  → native stop      (proves the private endpoint quiet)
  → start-bot.sh     (resumes that exact Claude session UUID)
```

**Managers are excluded** — identified by `MANAGER_TMUX == BOT_ID` (`bot_is_manager()` in `claudlobby/_runtime_scripts/lib-common.sh`) — because a manager's long-horizon orchestration context is the least summarizable. Managers still get Mechanism 1's daily reload; they just never get auto-restarted for the binary. They pick up a new binary on any natural restart or a deliberate human-initiated one. The weekly job is opt-in and a scheduled restart may fail or wait for the session; its schedule does not guarantee a one-week staleness bound.

This job is **composed-but-dormant by default** (`enroll: false` in `claudlobby/system.yaml`) — bouncing workers is disruptive enough that a fleet opts in explicitly:

```yaml
fleet:
  defaults:
    jobs:
      weekly-worker-restart: { enroll: true }
```

**Loud-failure contract:** a worker that doesn't come back raises `emit_failure_alert`, same as Mechanism 1.

## Native conversation continuation

Routine Git updates and planned restarts do not ask the model to write a
checkpoint or invoke a restore Skill. Claude Code continuously persists the
conversation; the lifecycle owner records its exact native session identity in
`data/native-session.json`. A composed SessionStart hook binds that identity to
the configured account, bot working directory, private tmux process and transcript.
A `/clear`, an in-pane `/resume` or a fork replaces the UUID only for that same
native process, so the next restart continues the conversation that was on
screen; a compaction never changes it. Headless child sessions cannot replace
the bot's receipt. A capture the hook refuses records a `native_capture_refused`
event (notice) with its reason, as well as the line on the pane.

Before a planned stop, the shared owner waits within its existing bounded wait
for an empty idle prompt, without sending a message. Identity or account drift
refuses immediately. It retains a bounded transcript prefix proof and rechecks it
after the native stop has proved quiet. The updater keeps the same request while
waiting; `host update status` counts its consumers in each checkpoint state, and
`host update status --full` shows each consumer's. Deliberately
stopped bots and timer schedules retain their original intent.

`start-bot.sh` resumes only the retained UUID with `--resume`, preserving current
composed model, permissions and MCP flags. `--system-prompt-snapshot off` refreshes
current composed instructions; Claude Code 2.1.257 or newer is required. A matching
process-bound SessionStart confirms continuation before readiness is reported.
Continuation sends neither a restore prompt nor the authored startup prompt. A
new bot instead receives an explicit fresh UUID and its normal startup prompt.

A planned restart can choose a fresh session instead: `bot restart BOT --fresh`,
which the `restart` skill uses. It waits for the same idle prompt and session
proof, then, last before the unit restarts, retains a new UUID in the receipt in
place of the current one. The launch starts it with `--session-id`, as it retries
any launch that never reached SessionStart; the retired process cannot claim it,
and its transcript stays on disk. The restart succeeds only once SessionStart
has confirmed the new UUID. Every fresh UUID, this one included, first submits
`SESSION_RESUME_COMMAND` when the handoff is under `RESUME_MAX_AGE_S` (86400 s)
old, then the authored startup prompt. The handoff is the one the replaced
session saved (the renewal records which session it replaced and passes over one
that was given nothing): its own
`R/sessions/<native session ID>/handoff.md` (R is the bot's `CLAUDNA_STATE_DIR`, `<bot dir>/data/claudna`) when it has one, else
`.claude/session.md`. A self restart into a fresh
session also requires a handoff under 300 s old, when it is requested and again
after the idle wait. If the unit restart fails after the new UUID is retained,
the old session runs on and a restart that would continue it refuses; `bot
stop --now`, then `bot start`, starts the fresh session.

A start that cannot continue the retained session refuses, and the bot stays
down while its service manager retries the start. It pages once per reason
(`native_launch_refused`), naming the way out: `bot start BOT --fresh` retains a
new UUID the same way and starts the unit. A job the retries still hold loaded
with no ready session (a Linux unit `activating` between tries or mid-start, a
launchd job relaunching) is first stopped as `bot stop --now` stops it, without a stop
record, so the command is `bot stop --now` then `bot start --fresh` in one; a unit left
`failed` starts directly. A launchd job waiting to relaunch (`state = spawn
scheduled`, no PID) reads `activating`, as systemd shows the same wait, and this
update's parking recheck still refuses it outside a restore. Nothing replaces a
conversation by itself; a person decides (#2713).

A start can be cut off after Claude Code came up and before the start typed anything.
That session holds no conversation: Claude Code writes the transcript with the first
input. So the next start retains a new UUID as `--fresh` does and submits the resume
command and the authored startup prompt, when three things hold: the file by which a
start says that its input is not in yet is still there
(`state/pane-send/<socket>--<session>.starting`), no input reached the bot since that
start, and the receipt holds no checkpoint. Otherwise it refuses as above, also when
that file did not reach the disk before a power cut. A session that was given anything
is continued, and its startup prompt can be missing. A `CUT_OFF` line in `startup.log`
names both cases. Two starts cut off in a row page once (`start_cut_off`), except while
systemd retries them: `crash_loop` names that.

Missing or invalid transcript/session evidence refuses before stopping a running
bot. For a running pre-feature bot without a receipt, the same checkpoint owner
can adopt its exact PID-keyed Claude provider record. It checks the configured
account, cwd, UUID, interactive process and native process start, then rechecks
that binding before recording the ordinary continuation proof. Adopted receipts
retain their provider-process provenance until a validated SessionStart hook
confirms continuation. Later checkpoint attempts re-read the same PID record,
including a same-process `/clear`, and the stop owner performs a final
currentness check before its native action. This does not make external terminal
input atomic with a stop. Darwin binds provider process start to UTC native process time. Linux binds it
to `/proc/PID/stat` start ticks and the exact machine-ID/PID-namespace domain
recorded by Claude. Missing or mismatched kernel evidence refuses. The Linux
record shape has read-only native evidence; a full Linux update trial remains
a separate acceptance step. Existing malformed receipts are never
replaced through adoption. Already stopped older bots remain stopped; selecting
their historical conversation for a later start is outside this slice. No path
guesses the newest transcript or silently falls back to model handoff. Native continuation does not read or change optional handoff
receipts; pending, unknown, malformed or unreadable receipts do not block it.
`bot handoff` remains an optional explicit tool with its own no-resend protection,
rather than a prerequisite for routine updates. Crash recovery can resume only what
Claude durably saved; it does not claim interrupted work completed or replay
unknown tool effects.

## Relationship to PR #399

PR #399 added `claudlobby/_runtime_scripts/update-claude-code.sh` with a daily **fleet-wide bounce** — every bot, managers included, restarted once a day whenever the binary changed. That bounce is the literal daily-reset context-loss pain this lifecycle removes. It is **retired**: `update-claude-code.sh` is now download-only. Its daily binary download **survives unchanged**. The bounce it used to perform is replaced by the weekly worker-only lossless restart (Mechanism 2) plus natural restarts — both now resume-on-start instead of cold-starting.

## Reference

| Script | Role |
|---|---|
| `claudlobby/_runtime_scripts/reload-fleet.sh` | Mechanism 1: selected plugin update + mark reload-pending |
| `claudlobby/_runtime_scripts/update-claude-code.sh` | Daily binary download only (no restart) |
| `claudlobby/_runtime_scripts/weekly-worker-restart.sh` | Mechanism 2: weekly worker-only lossless restart |
| `claudlobby/_runtime_scripts/keepalive.sh` | Consumes `data/.reload-pending` at a bare prompt; also the crash-restart entrypoint |
| `claudlobby/_runtime_scripts/start-bot.sh` | Starts an explicit native UUID or resumes its exact retained transcript with current composition; startup injection is fresh-session only |
| `claudlobby/native_session.py` | Process-bound native metadata and bounded transcript proof shared by update and restart |
| `claudlobby/bot_operations.py` | Explicit Claude handoff through `bot handoff BOT` before a fresh start |

Full design history, decision forks, and rationale: `documentation/plans/archive/2026-06-14-fleet-skill-plugin-update-lifecycle.md`.

### Stop one supported job without a rollout

From an operator shell, `host supervision stop --host-job plane-daemon --json`
stops and de-enrolls this installation's committed recorder (`--host-job plane-owner` is the only other host job it accepts). For a selected
fleet, use `--fleet FLEET host supervision stop --fleet-job NAME --json`, where
NAME is `keepalive`, `fleet-pulse` or `log-rotation`. Include the stable
installation CLI and explicit `--root DATA` as for other lifecycle commands.
The command resolves a complete family from committed configuration; it accepts
no native label, path, wildcard or arbitrary job. It does not change authored
configuration, delete generated definitions or retire task/registry history.

Only native-owned child lifetimes are supported. A job with
`AbandonProcessGroup=true` or `KillMode=process` refuses before effects. The
shipped keepalive job intentionally abandons its background emitters and is
therefore **not supported** by this stop command. A separately reviewed finite
canary may explicitly set `fleet.defaults.jobs.keepalive.abandon_children: false`
using the existing authored override; that can terminate a background heartbeat
at sweep exit. Do not change production defaults to make teardown pass.
Custom recorder socket/command overrides, template families, absent or partial
families, ambiguous ownership and unsupported native policy also refuse.

Darwin also checks the loaded top-level native properties, rather than
inferring child ownership from the installed plist. Only the captured
non-abandoning flag vocabulary is supported. A user recorder may also
report the exact hosted Mac combination `keepalive | runatload | inferred
program | system service | tle system`. Neither extra flag is accepted
alone. Missing, malformed, duplicate or unknown policy refuses. The true-policy token was captured from an
OS-delivered system-domain job and the false policy from GUI jobs; this source
check is not a native Mac teardown acceptance claim.

The stop captures process/native witnesses before effects. Linux stops the
schedule before its service; Darwin stops the exact selected domain's job.
Installed nodes are removed only after native/process quiescence; the recorder
also requires its admitted endpoint identity, quiet socket and released lifetime
lock. Remaining or unknown witnesses report an incomplete stop, retaining the
installed definition where possible. Read the exact member outcomes after any
failure; a timeout may already have stopped a member. There is no automatic
repair/replay or promise to discover arbitrary detached processes. A missing
family is not silently adopted as a completed stop.

Installed absence persists across an ordinary update even when authored
`enroll` remains true. `host job run` requires installed placement and cannot
re-enroll the job. Run and stop share a fail-fast effect lock inside the runtime
admission/update fence. This command adds no start/re-enrollment or durable
intent registry. Preserve its JSON outcome with the operator's evidence.

For a disposable fleet, stop its supported health jobs first, use whole
`fleet stop --now` (without `--workers`) to stop all bots, and stop the recorder last.
A completed stop must prove all selected families absent and owned writer
witnesses quiet. The independent updater is not a packaged job: observe it
naturally exited after its operation finishes; never pass its label to this
command. Source checks alone do not establish native Mac/Linux teardown or
permission to activate a fleet on a protected host.
