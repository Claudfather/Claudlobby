# Validating changes to how a bot behaves

claudlobby's job is to make bots behave a certain way. A change can compose perfectly — the env var lands in `bot.conf`, the hook lands in `settings.local.json` — and still not *behave* as intended: the event doesn't fire, the alert doesn't send, the guardrail doesn't bite. **Unit tests prove composition. Only running proves behavior.**

So any change to how a bot behaves at runtime is validated by an empirical loop, not just a green test suite.

## The loop: Deliver → Add config → Recompose → Observe

| Step | What you do |
|------|-------------|
| **Deliver** | Make the code/library change (a claudlobby/_runtime_scripts/ script, hook, protocol, guardrail, principle, or composer field). |
| **Add config** | Set the relevant field(s) in `fleet.yaml` (e.g. `observability.activity_stuck_threshold: 60`). |
| **Recompose** | Commit the reviewed source and apply it with `host update apply FULL_COMMIT` from an operator shell, using the stable installation CLI ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)). `apply` is effectful, not a preview; inspect it with `host update status`. `host update apply` refuses while a `fleet.yaml` edit waits, so the field from the step above goes in after it, with `config apply`. Confirm the change in the composed `bot.conf` / `.claude/settings.local.json` / `CLAUDE.md`. `config diff` reports drift of published output only; it does not preview edited authored source. |
| **Observe** | Run it and watch the real behavior fire. |

The first three are cheap and deterministic. The fourth is the one that matters and the one teams skip — so claudlobby ships a harness for it.

## Disposable two-bot runtime

From a prepared disposable export with private HOME and TMPDIR, run
`.venv/bin/python -m pytest -m harness tests/scenarios`. This needs tmux and a real
user manager (a graphical launchd login or a running systemd user manager).
The scenarios exercise an offline provider, the real supervisor and a private
Plane recorder. The first pulse is quiet. The second raises `pane_stuck` for
the worker's static pane, and not for the manager, which waits at its
prompt. After a watchdog sweep, the manager reads `IDLE` and only the
worker raises it again. Other scenarios check cold readiness, a
deliberate stop across a pulse and watchdog sweep, worker loss and a
recurring failure that clears before the next eligible sweep. Keep using the existing
instruments for all other cases, including real provider and bridge checks.

The concurrent-send scenario starts two public sends to the same manager
after a separate control receipt. Each send carries 300 numbered tokens.
The private tmux servers use the original check’s 250×60 terminal to keep
the offline agent’s prompt visible as it echoes long input. Require both
send calls to overlap and both message IDs to have delivered byte integrity.
With `--worker-activity turn`, verify a fresh control receipt after both sends.
In `bot logs manager`, expect exactly three new `other` lines in
`canary-input.log` after the first control, including the closing control.
For the lock control, run `test_overlapping_chunked_sends_to_one_pane`
in `tests/test_message_transport.py`. With independent locks the second
sender must refuse held input. With a shared lock both messages arrive intact.
Keep the separate held-input control in `tests/test_pane_send_lock.sh`.

For a manual run, use `claudlobby --json canary up` without a root, fleet or seed
selector. Keep the launching Python environment available until teardown.
The result names the private CLI, data root, HOME, TMPDIR, fleet and ID.
Start **every** private CLI command, including reload and pulse, from an
empty environment. Supply only a trusted PATH, a UTF-8 locale, the returned
HOME and TMPDIR, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`
and on Linux the user manager's XDG_RUNTIME_DIR. Host Git settings can hide
untracked files. Inherited escalation settings can route alerts outside the fixture.
Run `--json --root ROOT --fleet canary fleet reconcile`. Both sessions should be
`ready`. This fixture has no messaging channels and schedules no periodic
jobs. A warning about the absent escalation destination is expected.

For the missing-token check (#608), use `canary up --tokenless-bridge`
on its own. Both offline bots have synthetic Telegram handles and neither
has a channel, token or destination. Only the manager expects the omission.
It starts with `BRIDGE_SKIP` in `bot logs manager`. The worker starts
separately so the test can observe the failure.

Run `bot start worker` in this private installation. Expect it to fail
without waiting for the readiness limit, and to say that the worker has no
Telegram token. Check
`bot logs worker` for `BRIDGE_MISSING no_token` and require one worker
readiness timeout and one bring-up alert before `fleet pulse`. After the
pulse, check `event list --type bridge_down --source pulse` for the worker
alone. This exercise cannot measure real bridge delivery or startup latency.
If the unconfirmed worker session is live, use the original launcher to
run `canary crash ID` for its offline agent before `canary down ID`.

For the environment check (#1226), use `canary up --with-env-tiers`.
In `bot logs worker`, compare the synthetic labels in `canary-tiers.log`
with `config explain CANARY_TIER_CONTEST --bot worker` and the other
`CANARY_TIER_` keys. Each tier supplies its own label. `CONTEST` resolves
at the bot and `GUARDED` keeps the host assignment after scaffolding.
Expect `config explain CANARY_TIER_BLANK --bot worker` to report
`BLANKED` and exit 4. Run `bot stop worker --now` and `bot start worker`.
Check for a different worker pane and two identical log entries.
The log contains fixed labels, an empty string, or null for an unknown
or missing value. The boolean `host_placeholder` must be true on both
launches. It reports whether the worker received the synthetic host
placeholder without recording its value.

In the private installation, `host credentials reconcile` should exit 4.
Require an OK finding for `GITHUB_PAT` from the host tier. The only failures
should be the six undeclared `CANARY_TIER_` keys visible to the fleet.
The bot-only key is outside that report. The fixture declares the variable
through `git_credentials` for a synthetic organization, so no server is
equipped and no GitHub request is involved.

For the roster check, start a fresh fixture with
`claudlobby --json canary up --with-undeclared-dir`. The fixture has an
inert directory named `retired` with no account, unit or process.
Before the sweep, confirm that `fleet uptime --window 24h` includes
`retired` and `fleet reconcile` lists only `manager` and `worker`.
After the worker exits, run `fleet pulse` once before recovery. Expect
one worker `session_missing` in `event list --source pulse` and no
`retired` row in the summary or the events. Use a normal fixture without
this option for cost and uptime measurements.

To check delivery across a manager restart (#831), add `--worker-activity turn`
when creating the roster fixture. After the first pulse, keep the worker down
and run two more pulses. In `bot logs manager`, the offline agent's
`canary-input.log` should show one `[FLEET-PULSE] worker session_missing`
submission across the three pulses. Wait just over two seconds, then add
`FLEET_PULSE_RENOTIFY_AFTER_S=1` to the clean environment for the fourth
pulse alone. Expect a fourth `session_missing` event and a second
submission to the same manager. The default remains six hours.

Pulse once more with the default interval before restarting the manager.
Require five events and still only two submissions to the same manager.
Run `bot restart manager`, verify a new manager pane with `canary servers ID`,
then pulse again. Expect a third submission after the new `listening`
line and six worker events in total.
Recover the worker with `canary tick ID`. A healthy pulse must show the
worker up, still with six events and three submissions. Run
`canary crash ID` again inside the quiet window and pulse once the
worker exits. Expect a seventh worker event and a fourth submission,
with no further change of manager. Recover the worker before teardown.

The offline agent keeps hook diagnostics off the input line. If a hook
writes to stderr or exits nonzero, look for `canary-hooks.log` in
`bot logs`. It records the event, exit code and whether stderr had output.
It omits the output itself because hooks can echo prompt text.

For fresh startup, run `canary up --manager-dialog`. In `bot logs manager`,
wait for `listening` and `authored startup` in `canary-input.log`. Verify a
control message adds `other`. Ignore `input` lines. Run `bot restart manager`
and check for a native handoff and a changed manager pane in `canary servers ID`.
Wait for a new `NATIVE RESUME` in `startup.log` before verifying another control.
Only `listening`, `resumed` and `other` should follow in the input log. The
offline manager accepts a resume only for an existing fixture transcript.

For the unreadable manager check (#997), use `canary up --manager-dialog`.
Request `fleet reload`, wait two seconds and run `canary tick ID`.
The idle manager displays an error after receiving the reload. Wait for
`dialog shown` in `bot logs manager` before running the second tick.
Its two `bot.heartbeat` samples should show IDLE then UNKNOWN. Run
`fleet pulse` twice, waiting one second before each sweep. Expect two
manager `pane_unknown` events with the same `unknown_since_epoch`
and no manager `activity_stuck`. The automated scenario gives just
these two pulses a private offline channel. Its receiver replaces
the HTTP client and saves fixed labels in `canary-alerts.log`.
Require exactly one `manager pane_unknown` submission after the first
pulse and still just one after the second. Delivery to a real test
channel requires a separate observation.

In a fresh `--worker-activity held` canary, wait two seconds, tick,
wait one second and pulse. Expect HELD and one worker `input_held` event.

For the account control, use `--worker-activity limited`. On first
launch the offline worker reports one synthetic `StopFailure` with no
reset time. Wait for `limit shown` in `bot logs worker` and one
`usage_limit_hit` event. Tick, wait one second and pulse. Expect LIMIT
and one `usage_limit_held` event.

In each of these three disposable fixtures, stop and start the affected
bot. A stop discards unsent input. Verify the new pane and unchanged
peer with `canary servers ID`. Run `fleet pulse` before another tick,
within five minutes of the original observation.

| Fixture | First pulse after starting | Further check |
| --- | --- | --- |
| Unreadable manager | No third `pane_unknown` | No second Read to mask a stale observation |
| Held worker | No second `input_held` | Wait two seconds, tick, wait one second and pulse. The recreated draft has a later `held_since_epoch`. |
| Limited worker | Second `usage_limit_held` with the original `since_epoch` | Tick and pulse. Expect IDLE, no third alert and no automated resume. |

For the uncommitted work check (#1728), use `canary up --with-projects`.
It creates four local Git repositories in the private worker's projects
directory. Run `fleet pulse` twice at least one second apart. Read
`event list --type wip_uncommitted` after each sweep. Expect no event for
`clean`, an edit and an untracked directory for `mixed`, only an untracked
directory for `untracked` and ten of eleven paths for `capped`. Each
reported checkout should age from zero to at least one second.

To check the busy worker exemption (#611), start a fresh canary with
`--worker-activity turn` for a static interrupt hint or `--worker-activity tool`
for a simulated Read that runs the composed PreToolUse hooks. In the latter
case confirm a single worker `tool_call` in `event list`. Run `fleet pulse`
twice at least one second apart before the first watchdog tick. For the tool
case, finish both pulses, the reload and the tick within 180 seconds of
the Read. Expect no
`pane_stuck`: the worker is busy, and the manager waits at its prompt.
Without either option the worker's static pane should trigger the alert.

All worker activity fixtures omit MCP packages and plugins. Run
`fleet reload` after the pulses above or in a fresh canary with
`--worker-activity held` or `--worker-activity stalled`. Expect both bots
to be marked. Run `canary tick ID`, waiting two seconds first only for
held and stalled workers so the simulated Reads age past their one-second
activity window. Only the idle manager should receive both reload commands.
The turn and tool workers must stay BUSY on an interrupt hint alone or
a recent Read over a line that is no prompt, respectively. The
corresponding public scenario is `test_pane_stuck_spares_busy_worker`. To check the pending
and idle markers directly, run `test_busy_tick_keeps_reload_pending` in
`tests/test_plane_keepalive_door.py`.

For the tool case, pulse again after the BUSY tick while the Read is
still recent. Expect no worker `pane_stuck`. Wait just over two seconds
and set `KEEPALIVE_ACTIVE_WINDOW_S=1` for the next pulse alone. Expect
one worker `pane_stuck` from `pulse` and no new input in the worker's
`canary-input.log`: the Read no longer counts, and the pane shows neither
a turn nor a prompt.

For a held or stalled worker, wait another second after the tick.
Then `fleet pulse` should report `input_held` or
`activity_stuck` for the worker respectively. In `bot logs manager`,
`canary-input.log` records input arrivals and a fixed set of received
command and alert phrases. The worker should receive no keystrokes.
The manager keeps the last command visible above its prompt and a footer
below. Expect only the two reload submissions before the alert. Ignore
`input` lines, which count reads. An extra Enter adds an `other` line.

Run `canary clear ID --activity` to have that offline worker discard its
simulated draft or end its simulated turn. The offline provider resets its
input buffer and display, leaving the real activity and reload markers alone.
Wait for a new `prompt reset` receipt in `bot logs worker` before running
`canary tick ID` again without requesting another reload. Expect one reload
per bot across both sweeps and two IDLE bots on the second sweep.
Only these two profiles support this operation. Disarm recurring exits
separately with `canary clear ID`.

Repeat the missing-session and legacy missing-unit checks (#831) with
`--slow-manager` added to `canary up`. The offline manager waits three
seconds before entering raw mode on each launch. Before the first pulse
and after each restart, use `bot logs manager` to confirm a new
`delayed prompt drawn` line in
`canary-input.log`. The same alert counts must hold in both variants.

For the legacy socket check (#611), use `canary up --with-legacy-pulse`.
The only additional fixture option allowed here is `--slow-manager`.
This adds three observation rosters, `legacy`, `paired` and `outage`, inside the
disposable installation. Only `canary` owns the sessions. Use a **fresh
installation for each view** because every view sends its alerts to the
same manager's pane. The `legacy` roster observes those same private
sockets with no manager service name and a different, absent worker service.
The legacy roster also declares `absent`, a second worker with no service
binding and no running session. It starts no additional unit or pane.
Use the clean environment above for all six pulses. Run
`--json --root ROOT --fleet legacy fleet pulse`. Expect `manager up ok`
and `worker up unit-missing`. Save `canary servers ID` for comparison.
After `canary crash ID`, wait for `canary servers ID` to show a null
worker and the original manager. Run the second `--fleet legacy fleet pulse`
before recovery. Expect `worker DOWN unit-missing` while the manager stays up.
No observation roster installs units, channels or timers.
**For this socket check, pulse only the legacy roster.**
Another roster's pulse would send its own alerts to the same
manager's pane. Run `canary tick ID` to recover the real worker
before the third pulse. Verify a new worker pane and the original manager with
`canary servers ID`. Pulse the legacy roster a third time. The worker is up,
but its legacy unit is still absent. Expect three `unit_missing` events
on that roster and one submitted `[FLEET-PULSE] worker unit_missing`
in the canary manager's `canary-input.log`.

For the fourth legacy pulse alone, use the shortened reminder procedure above.
Require four `unit_missing` events and a second submission to the same manager.
With the default interval restored, pulse `legacy` a fifth time. Require
five events with no further submission. Run `bot restart manager` on
the owning `canary` roster. Check that only the manager pane changed.
Pulse `legacy` a sixth time. Require six `unit_missing` events there and
none on `canary`. Require a third submission
after the new manager's `listening` line.

Each sweep must also show `absent DOWN ok` and record one `session_missing`
on `legacy` for `absent` alone. Only pulses one, four and six should deliver
both alerts to the same manager, in either order. Neither event belongs
on `canary`. Remove the fixture before other checks.

For the combined alert check (#2243), use a fresh `--with-legacy-pulse`
fixture. Pulse `--fleet outage` three times. Both worker registrations
are missing. Expect two `unit_missing` events per sweep and one
submission per worker in the manager log across all three sweeps.
The automated scenario also checks the offline channel. By the second
sweep, one message must name both workers. A third sweep must leave
the count at one.

For the paired recovery check (#831), start a fresh `--with-legacy-pulse`
fixture. Pulse only `--fleet paired`. Here the real worker has a private
socket and no service binding. The peer named `absent` has a missing
service. Lose the worker with `canary crash ID`. Both faults should reach
the manager once, stay quiet inside the reminder window, then reach that
same manager again after six hours. The automated test supplies a fixed
epoch to one pulse at a time, leaving the host clock and the default
reminder interval alone. The elapsed study uses real time.

Check for silence on the next ordinary pulse. Restart the manager on
`canary` and check that it receives each alert once. Run `canary tick ID`
to recover the worker and pulse while healthy. Lose it again and pulse.
The replacement manager should now have two `worker session_missing`
submissions and just one `absent unit_missing`, even though the missing
unit was recorded on all eight sweeps. Recover the worker before teardown.

For a recorded stop (#2243), start a fresh `--with-legacy-pulse` fixture.
Run `bot stop worker --now --reason "offline maintenance"` on `canary`. Verify
the operator and reason on the committed `bot_stopped` event. Pulse the
owning roster first, before `legacy` sends an alert to that manager. Before
three days, the worker should read `stopped stopped` and only the two
control messages bracketing the pulse should be submitted.

The automated check uses a private clock for three consecutive pulses.
The first is just before the reminder is due. The next two use the same
instant three days after the stop returned. Require one `worker stop
reminder` in the manager log across those two pulses.

Pulse `legacy` with the worker still down. That roster has no stop record,
so the same manager should receive both alerts. On `legacy`, the worker's
`unit_missing` event must report a missing session. On `canary`, expect
no worker supervision fault. Run `bot start worker` on the owning roster.
Check for one new `bot_started` event from the operator.

The separate `test_stale_stop_cannot_hide_a_later_unit_loss` case keeps
a private copy of the canary's two unit registrations. After a real
`bot stop worker --now`, the first pulse sees those files with the native
service down and a clock just past the 15-minute stop grace period.
Expect one `service_down` alert carrying the missing session. The next
pulse sees the original home with the worker registration gone. Expect
`unit_missing` for that same unit and a second manager submission.
The scenario infers cleanup from the second verdict. Only the runtime
reads and removes the stop record.
Keep the separate failed-service and combined channel checks.

To check held manager input (#2120), start a fresh `--with-legacy-pulse`
fixture. Run `canary manager ID hold-draft` and wait for `draft held` in the
manager's input log. Run `canary tick ID` and verify a HELD heartbeat.
Pulse `legacy`. Both events should be recorded without a single new
input or submission in that log. Run `canary manager ID discard-draft` and wait
for `draft discarded`. Only the untouched synthetic draft can be cleared.
The next pulse must deliver both alerts to the original manager. A third
pulse must record both events again without another submission.

To check an unresponsive manager (#2120), start a fresh legacy fixture.
Pulse once and verify both alerts were submitted. Run `bot restart manager`
on the owning roster and confirm the pane changed. Run
`canary manager ID ignore-input` and wait for `ignoring input` in the
manager log. Pulse `legacy` twice. Pulse two should record
one `send_unsubmitted` with reason `payload-not-shown` and box `drawn` for the two alerts.
Look for `ignored input` and no `ignored Enter`. Pulse three must add
no input. Run `canary manager ID accept-input`, wait for `accepting input`,
then pulse a fourth time. The same manager must still receive nothing.
Within the 30-minute retry interval, run `bot restart manager` on the owning
roster. Verify the manager pane changed. The fifth legacy pulse must
submit both alerts to the replacement. Require five events per fault
and only the original `send_unsubmitted` across all five pulses.
The last two launches must report the same tmux session number in the
offline manager log even though the pane fingerprints changed.

For expiry without a restart, use a fresh fixture. Begin at `ignore-input`
and repeat the three pulses through `accept-input`. Wait just over two
seconds. Set `FLEET_PULSE_HELD_PUSH_FLOOR_S=1`
for pulse four alone, or leave it unset and wait over 30 minutes from
the end of pulse one to check the default. Both alerts should arrive
once on pulse four and neither on pulse five. Require the original
panes, five events per fault and just the first failed push.

Repeat with a fresh manager and a clock rollback. The automated scenario
offsets epoch reads by one day into the past for pulse four only. A failure
that now appears to be in the future must allow immediate retry. Leave the
host clock and alert files alone.

In both automated retry cases, check that success cleared the retry delay.
Within 30 minutes of the first push, wait just over two seconds after
pulse five. Set only `FLEET_PULSE_RENOTIFY_AFTER_S=1` for pulse six.
Both reminders must reach the same manager once each. Expect six events
per fault and still only one `send_unsubmitted`.

To check a late prompt (#2138), run one legacy pulse in a fresh fixture.
Verify both submissions, restart the manager and confirm its pane changed.
Run `canary manager ID hide-prompt` and wait for `prompt hidden` in the
manager's input log. Start the second legacy pulse. From another terminal,
wait for the first new missing-unit or missing-session event in that roster.
Run `canary manager ID accept-input`. Require `prompt drawn` immediately
after `prompt hidden` with no input in between. Both alerts must arrive
in that sweep without a `send_unsubmitted` event.

Use the original CLI for fault and sweep commands. `claudlobby canary crash ID`
asks only the offline worker to exit. Confirm loss with the private CLI's
`fleet reconcile`. Run `claudlobby canary tick ID` to invoke the generated
one-shot through the managed launcher. On Linux an exited oneshot can remain
active and reconciliation can return `indeterminate`. Require the tick's
`worker_socket_before` to read `refused` or `absent` to confirm a quiet socket.
The existing watchdog requests the
restart from the native supervisor. Check the worker's `keepalive_restart`
event and the manager's `fleet uptime` samples. The fixture never enrolls a
recurring job. On Linux, startup links the two runtime units into the
private HOME so the first pulse and the watchdog both see registration. Teardown removes the
links along with the fixture. Leave one minute between sweeps when checking the normal cadence.

To check server isolation, run `claudlobby --json canary servers ID` before
and after `claudlobby canary crash ID --server`. This fault requires the
confirmed offline worker and two distinct private servers. It uses the
existing supervisor adapter to stop only the worker server. The read
reports opaque fingerprints for the socket and its live pane process.
Wait for the worker to report `null` (endpoint absent or refusing connections).
After one watchdog sweep expect a new worker pane and the original manager
socket and pane at all three observations. A refused read leaves the observation unknown.
The nested fleet test in `tests/test_fleet_pulse_manager_page.py` checks
that a failed send records `send_miss` for the caller.

With `canary crash ID --repeat`, the current worker exits on request. Each
replacement exits 15 seconds after launch.
`canary clear ID` disarms the fault and reports how many replacements exited.
Run the next sweep and confirm the worker stays ready beyond that interval.
The test measures recovery under the current watchdog. Supervisor retry
backoff and notification delivery have their own later acceptance tests.

Always remove the canary, including after a failed test, with the command that
`canary up` prints after "Remove with" (`remove` in its JSON). It names the CLI
that started the canary. The canary's own CLI refuses `canary down` before it
stops anything, and prints that same command.
If `canary up` was cut off before it printed that, `claudlobby canary list`
gives the ID: run `canary down ID` with the CLI you ran `up` with.
If that CLI is gone, prepare a fresh export of the same revision and
repeat `down` there with the same ID. The fixture retains its core Python
dependencies and still requires the host Python installation.
The directory marker, recorded configuration, labels and native placement
must agree. A refusal leaves the remaining evidence in place for inspection.
Do not repurpose the fixture or remove its files by hand.

## `harness/validate-bot-change.sh` — the Observe step, runnable

For the observability / trust-loop behaviors, this harness *is* the Observe step. It:

1. stands up a throwaway bot + a manager session in a temp root (no Claude auth, no real fleet),
2. seeds a stale tool-call marker and simulates a missing Telegram poller,
3. runs the real `fleet-pulse.sh` sweep against it, and
4. **asserts** that `activity_stuck` and `bridge_down` events land on the plane (`claudlobby event list --bot <bot>`) and that the manager receives a `[FLEET-PULSE]` push.

```bash
# from a development checkout, with uv, tmux and node
python3 bin/test-local.py -m harness tests/test_validate_harness.py   # passes = behavior matched intent
```

That command gives the script an export, an environment and a `HOME` of its own. Run directly, the script writes units under your `HOME` and leaves empty ones there.

Use `tests/test_fleet_pulse_overdue_episode.py` for expired, overdue and orphaned
assignments and for idle workers. It checks the manager’s submitted alerts against
Plane events.

Cover new pulse checks, event types and watchdog decisions with a public
canary scenario when the CLI exposes the behavior. For internal observations,
extend an existing Python test. Keep the shell checks until their replacements
demonstrate the same effects.

> This harness already earned its keep: it caught a `fleet-pulse.sh` bug where a `bot.conf` missing a `BOT_SERVICE` line aborted the **entire** fleet sweep under `set -euo pipefail` — invisible to every composer unit test, because composition was fine; only *running* the sweep exposed it.

## When the behavior needs a live bot

Some changes (a skill's actual output, a guardrail's enforcement, a protocol's workflow) can't be asserted by the headless harness. For those, run the loop by hand in a native canary: an independent installation with its own data root and native labels, never a production root or another fleet inside one (`library/protocols/canary-rollout.md`). Use that installation's stable CLI (`INSTALL/bin/claudlobby`) with an explicit `--root` on every command. Applying and inspecting follow [Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery); first-fleet preparation follows [Getting started](getting-started.md). Updates cover the whole installation, so they take no `--fleet` or `--seed`:

```bash
"$CLI" --root "$CANARY_DATA" host update apply FULL_COMMIT --json
"$CLI" --root "$CANARY_DATA" host update status --json
# After an interruption, continue the original operation:
"$CLI" --root "$CANARY_DATA" host update continue --json
# drive the affected path, then observe:
"$CLI" --root "$CANARY_DATA" event list --bot <bot> --limit 20   # the plane's rows for the bot
"$CLI" --root "$CANARY_DATA" fleet uptime --bot <bot>             # heartbeat history, from the plane
"$CLI" --root "$CANARY_DATA" fleet utilization                    # busy share of observed heartbeat time; no history is unknown
"$CLI" --root "$CANARY_DATA" --fleet <fleet> bot session BOT      # inspect the selected private session
```

Inspect the update's outcome, including any bot restarts it performs, before driving the path.

Write down what you saw: *"composed `<fleet>`, restarted `<bot>`, invoked `/<skill>`, observed `<result>`."*

### Reaping a throwaway (guaranteed teardown)

The Git updater currently refuses removal of declared native consumers, and `bot remove` reports that limitation without deleting anything. Do not remove a declaration and assume its service disappeared. `bot stop BOT` pauses a declared bot; it is not permanent teardown. Retain the isolated canary root and its evidence until an operator has verified native teardown. This limitation must be resolved before treating disposable-canary cleanup as a supported product flow.

## In review

Cite the observation in the PR body — claimed evidence is not evidence. See `library/lessons/review/empirical-verification.md`; reviewers gate bot-behavior PRs on a cited Observe step, not on "the composer test passes."

## The gate as the root CLAUDE.md stated it

The root `CLAUDE.md` stated this gate in full until #2035; it now keeps a summary.

Any change that affects **how a bot behaves at runtime** (claudlobby/_runtime_scripts/ supervision & observability scripts, hooks, skills, protocols, guardrails, principles, composed `bot.conf` env) must be **empirically validated** before merge. Unit tests prove *composition* — that the env var lands in `bot.conf`. Only running the code proves *behavior* — that the event actually fires, the alert actually sends, the bot actually does the thing. Follow the loop:

1. **Deliver** — make the code/library change.
2. **Add config** — set the relevant field(s) in the canary's authored `fleet.yaml`.
3. **Apply in an independent canary** — a separate installation with its own data root and native labels (distinct fleet/bot labels, host `unit_prefix`, Plane state and throwaway channels). Prepare it per [Getting started](getting-started.md) and apply the reviewed commit with `host update apply FULL_COMMIT` ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)); inspect with `host update status`. Confirm config, skills and permissions in the published output; `config diff` covers published-output drift only. An update is a whole-installation operation, so never use a production root to simulate a single-bot canary.
4. **Observe** — run it and watch the real behavior:
   - For observability/trust-loop behaviors: `validate-bot-change.sh` ([how to run it](#harnessvalidate-bot-changesh--the-observe-step-runnable)) stands up a throwaway bot + tmux sessions and asserts the events fire end-to-end. For new coverage, follow [the rule above](#harnessvalidate-bot-changesh--the-observe-step-runnable).
   - For other behavior: use the canary's stable CLI to drive the affected path, then inspect `event list --bot BOT` and the receiving session. Keep existing production no-restart holds in force.

**Cite the observation in the PR body** ("ran `validate-bot-change.sh` → activity_stuck and bridge_down fired and the manager received the alert") — claimed evidence is not evidence.

**When a change matches an externally produced shape** (a plugin's injection, a carrier's response, a tool's output), ground the canonical fixture in a **live capture** — a transcript or real response — never in reading the producer's source; and commit the capture's **shape, never its identifiers** (the repo is public). Four gauntlet rounds on the Telegram carrier (#1404/#1411) each found the same class: fixtures certifying a shape reality does not produce, the last one shipped and silently dropped the operator's first live message. This is also how latent bugs surface: the harness above caught a `fleet-pulse.sh` sweep-abort that every unit test missed.

**This gate proves the code; it does not prove the rollout.** Clearing it is mandatory for every runtime change. Separately, when a change to the framework itself (claudlobby, clauDNA, claudron) ships **live fleet-wide** — supervision/`lib` scripts, plugins, the bridge, composed `bot.conf` — the manager should *by default* validate an independent canary root before coordinated production rollout: a strong default for fleet-wide framework changes, not a universal mandate (skip it for single-bot, product-repo, or non-runtime work). See the `canary-rollout` protocol.

## Boundary: this is not Claudosseum

This loop is **pre-merge change validation** — does *this* change work. It's a claudlobby dev/operator discipline. **Longitudinal scoring** of which behaviors actually perform across hundreds of real runs ("trials and combat") is Claudosseum's job; claudlobby only *emits* the structured telemetry (the plane's rows, the same the fleet's own doors read) for it to consume. See `PROJECT_MISSION.md` sibling boundaries.
