---
title: Fleet Observability — Where to Look
description: Decision tree for diagnosing fleet issues from logs, events, and CLI tools
---

# Fleet Observability — Where to Look

## Quick Reference

| Question | Where to look | Command |
|----------|---------------|---------|
| Is the fleet healthy? | Fleet status dashboard | `claudlobby fleet status` |
| What happened recently? | The plane (`state/plane/plane.db`) | `claudlobby event list --critical --limit 20` |
| Is a specific bot stuck? | The plane's heartbeat samples | `claudlobby fleet status` (the newest heartbeat) / `claudlobby fleet uptime --bot <bot>` (the history) / `claudlobby event list --bot <bot> --source keepalive` (the transitions) |
| Why did a bot restart? | Keepalive events + journal | `claudlobby event list --bot <bot> --type keepalive_restart` |
| Did a script fail? | Script error events | `claudlobby event list --type script_error` |
| Is a service down? | systemd journal | `journalctl --user -u <BOT_SERVICE> -n 30` |
| What's the bot doing right now? | tmux pane | `tmux -L "$(tmux_socket_for_bot runtime/bots/<bot>)" capture-pane -t <bot> -p \| tail -10` |
| How long has the fleet been up? | Uptime metrics | `claudlobby fleet uptime` |
| What work completed? | The plane's fleet reports | `claudlobby --json fleet reports list --status completed --since "$CUTOFF"` (`CUTOFF` must be an offset-bearing RFC3339 instant derived for the intended window; follow `next_cursor`) |
| What did a manager decide at its last check-in, and why? | The plane (the check-in's `checkin_decision` rows, joined through `checkin_dispatch` to the task's status) | `claudlobby --json --fleet <F> checkin list --bot <b> --last`; inspect `data.items[0]` |
| How is a manager's check-in window distributed: actions, ask rate, what it could not read, dispatch outcomes — by project? | The plane (the decision rows, rolled up) | `claudlobby --json --fleet <F> checkin list --summary --since 14d` |
| Recent fleet or bot logs | Bounded selected log files, with missing sources reported per bot | `claudlobby --fleet <name> fleet logs --lines 20` or `claudlobby --fleet <name> bot logs <bot> --lines 20` |
| Last pulse snapshot | The fleet's pulse summary file | `cat state/pulse/<fleet>.pulse-summary.txt` |
| Is the observable-plane kernel healthy? | Plane kernel status (db/spool/quarantine) | `claudlobby plane doctor` |

> Every bot runs its own private tmux server (`-L <socket>`, the socket name is the bot's `BOT_SERVICE`/`TMUX_SOCKET`) since per-bot-tmux-socket isolation shipped. A bare `tmux -t <bot>` targets the shared *default* server, which has none of your bots on it. For the read-only pane inspection above, source `claudlobby/_runtime_scripts/lib-common.sh` from the repository root to resolve `tmux_socket_for_bot <bot-dir>`. To send work, use the public CLI's separate `task admit`, `task assign`, and `assignment deliver` operations; ordinary messages use `message send`. See [the CLI examples](../advanced-patterns.md#5-inter-bot-communication-and-reports) and `/fleet-ops` for arguments and receipt handling.

> **The plane is the fleet's only record.** `emit_fleet_event` and fleet doors land on `state/plane/plane.db`; `claudlobby event list` / `fleet reports list` / `fleet uptime` / `fleet status` / `brief` read it; `plane prune` ages its metric samples. Health: `claudlobby plane status` / `plane doctor`.

## Event Data Flow

```
Bot activity
  └─► bot-vitals.sh (hook)      ──► emit_fleet_event ──► state/plane/plane.db (source: vitals)
  └─► keepalive.sh (timer)      ──► bot.heartbeat / bot.session_up metric samples + keepalive_* events ──► the plane
  └─► fleet-pulse.sh (cron)     ──► emit_fleet_event ──► the plane (source: pulse)
                                ──► state/pulse/<fleet>.pulse-summary.txt (human-readable)
                                ──► [FLEET-PULSE] notification to manager tmux
                                ──► the fleet's alert channel, once an episode, when the bot is the fleet manager
  └─► emit_failure_alert / emit_fleet_notice ──► emit_fleet_event ──► the plane (anchored on the fleet, or the host for a host job; source: alert/notice)
      (start-bot.sh, reload-fleet.sh, …)      ──► [FLEET-ALERT]/[FLEET-NOTICE] nudge to manager tmux
Readers: claudlobby event list / fleet reports list / fleet uptime / fleet status / brief; the plane's samples age under `plane prune`.
```

## Event Types

### Critical (require action)

| Type | Source | Meaning |
|------|--------|---------|
| `session_missing` | pulse | Bot's tmux session is gone while its unit is active, or on a bot with no supervised service configured |
| `service_down` | pulse | Bot's systemd/launchd unit is installed and not active. Data: `unit`, `state`, `session` (`up` or `missing`): a down unit is one alert, never a `session_missing` as well (#2243) |
| `unit_missing` | pulse | The bot names a service, but its unit file is not installed and no stop was recorded (`bot stop` writes that record in `data/.stopped`): a unit lost with nobody having stopped it. Data: `unit`, `session`. Raised in place of `service_down` and `session_missing`, and escalated like them. A bot stopped through `bot stop` raises nothing (#2243) |
| `activity_stuck` | pulse | Bot is animating but hasn't made a tool call in >threshold seconds, counted from the latest of its last tool call, the last tick keepalive saw no turn running (IDLE, HELD or LIMIT), the start of keepalive's current watch (`.observed-since`) and the session's start (`.spawn`). Judged only while keepalive watches the bot (`.observed` within `KEEPALIVE_ACTIVE_WINDOW_S`, default 180 s): the page reads a missing `.idle` as a running turn, and a keepalive that stopped stamps nothing. Data: `last_tool_call_epoch`, `last_no_turn_epoch`, `observed_since_epoch`, `spawn_epoch` (each of the last three null with no marker), `elapsed_seconds` |
| `input_held` | pulse | The bot's input box holds text that was never submitted, past `OBSERVABILITY_INPUT_HELD_THRESHOLD` (default 300 s; `0` turns this page off), whether or not a turn is running: no message sent to the bot lands until the box is clear, and `turn` in the payload says which. A held box is not a hang: an operator presses Enter in its pane (under a running turn the Enter queues the text), and a restart would discard the text |
| `usage_limit_held` | pulse | A claude.ai usage limit stopped the bot and it is still held well after the limit's printed reset (keepalive's `LIMIT` verdict, past its resume window; #996). Data: `since_epoch`, `reset_epoch`, `limit`, `reset`, `screen`, `resume` (`off`, `armed`, or `tried` when keepalive already resumed it once for this reset). Paged in place of `activity_stuck`. The remedy is a prompt to the bot, never usage credits; no restart is needed |
| `pane_unknown` | pulse | keepalive has read the bot's pane as none of the states it knows (no running turn, no prompt, no held box and no usage limit: its `UNKNOWN` verdict) for longer than `OBSERVABILITY_PANE_UNKNOWN_THRESHOLD` (default 1800 s), with no tool call since. Data: `unknown_since_epoch`, `unknown_seconds`. After an idle tick such a pane keeps `data/.idle`, so `activity_stuck` cannot see it (#997). Look at its pane: a menu or a dialog may be waiting for a key |
| `overdue_dispatch` | pulse | A dispatched task passed its deadline with no terminal linked report. The manager is paged once per assignment (#2457) |
| `script_error` | lib | A lifecycle script exited non-zero |
| `bridge_down` | pulse / alert | Live tmux session, but the bot's Telegram bridge (channel poller) isn't delivering. Raised per-pulse by `fleet-pulse.sh` once down past `OBSERVABILITY_BRIDGE_DOWN_GRACE` seconds, and separately by `start-bot.sh` at bring-up on a verified-dark bridge or missing token |
| `reload_failed` | alert | Daily `reload-fleet.sh` plugin/skill update or `claudlobby generate` failed, or a run was killed or aborted before it finished (the reason names the step it died in; a SIGKILL is raised by the next run, #1924) |
| `plugin_update_failed` | alert | `start-bot.sh`: a required plugin's update failed at a bot's start. One alert per start, raised once the bot is up, naming the bot and each update that failed, with its exit status and the last line the update printed (for exit 127, the command and the `PATH` it was not found on), cut to its first 300 bytes; the start goes on without the update. A failed update in the daily reload is `reload_failed` (#3090) |
| `restart_failed` | alert | Weekly worker bounce (`weekly-worker-restart.sh`) failed to bring the bot back up |
| `rc_timeout` | startup / alert | `start-bot.sh`'s readiness poll (the Telegram poller's `bridge_state=up`, session-scoped) hit its `RC_READY_TIMEOUT_S` ceiling before the poller came up, so channel replies drop while inbound still arrives (the #533 outage class). Emitted once per (re)start; `fleet-pulse.sh` escalates it like its other crit types, so a fleet-wide TIMEOUT pages instead of sitting silent in every `startup.log` |
| `channel_refused` | alert | Claude Code skipped the bot's Telegram channel at connect (`Channel notifications skipped: <reason>` in the plugin's MCP log, its only record): the poller is up and outbound replies go out, but no inbound message reaches the session. Raised once per session by `start-bot.sh` at bring-up, which logs `BRIDGE_REFUSED` instead of `BRIDGE_READY`, and by keepalive when a running session's decision turns refused (#2423). The login refuses the plugin, so a restart on the same login is refused again |
| `native_launch_refused` | alert | `start-bot.sh`: the bot's start cannot continue its retained conversation. The launch printed `native continuation unavailable: <reason>` and the start exits 3, so the bot stays down while its service manager retries it. Raised once per reason (the launch's last line, cut to its first 300 bytes), which `data/.launch-refused` holds; a launch that succeeds removes it, so a later refusal pages again. The alert names the way out, `claudlobby --fleet FLEET bot start BOT --fresh`, which starts a new conversation from the bot's saved handoff. It first stops a job the retries still hold loaded with no ready session (a Linux unit `activating` or mid-start, a launchd job relaunching), as `bot stop` stops it. A person decides whether to take it (#2713) |
| `crash_loop` | pulse | The bot's unit fails EVERY start and systemd keeps restarting it: it is mid-start (`activating/*`, `active/running`) with at least 2 automatic restarts in this streak (`NRestarts`; #1769). Data: `unit`, `restarts`, `state`. Critical: `fleet-pulse.sh` escalates it and pushes the manager a note naming `logs/startup.log`, and for that bot raises no `session_missing` or `service_down`, whose remedies (re-enroll, restart) are wrong while systemd is already retrying; keepalive skips it rather than restarting. Both hold except in the few-millisecond `deactivating/stop-post` window between two attempts, which reads no verdict. **Its severity is stamped at ingest by the resident plane daemon, from the registry it loaded at start: a daemon started before a type was registered stores it with no severity until restarted, so it never reaches the escalation, `brief` or `events --critical` (the manager push still fires)** |
| `rolling_restart_stalled` | alert | `rolling-restart.sh` halted: a bot failed its restart or its bridge readiness, so the rest of the fleet was not restarted |
| `keepalive_failed` | alert | `keepalive-all.sh`: keepalive failed to run for a bot (admission or runtime), so the watchdog that restarts a dead session did not run for it |
| `keepalive_silent` | alert | `fleet-pulse.sh`: keepalive has not watched a live, supervised bot (unit installed, not stopped, session up) for `OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD` seconds (default 600, set per bot in `bots.<name>.env`; `0` turns this alert off, and the sweep says on stderr which bot it would have named), so `activity_stuck` is not judged for it. One alert an episode names every such bot; it is sent again at once when another bot joins, and on the re-notify window while the episode lasts, which ends at the first sweep that names none. Never named: a bot stopped through `bot stop`, one with no unit file (`unit_missing` pages it) and one with no session, which keepalive restarts, or leaves alone during a boot or a crash loop (`session_missing`, `crash_loop`). A keepalive that runs and fails every tick raises `keepalive_failed` as well. It also fires while the fleet's keepalive timer is active when one tick never returns: keepalive ticks a fleet's bots one at a time with no time limit, so none is ticked again until that tick ends |
| `alert_target_refused` | alert | The fleet's alert Telegram target was refused (`fleet-pulse.sh`, the key check): the watchdog's page channel is dark by configuration |
| `alert_pair_unreachable` | key-check | The hourly key check (`claudlobby/key_problems.py`): the fleet's alert chat is not reachable by its sender, or the sender holds no token |
| `key_problem_opened`, `key_problem_reminded` | key-check | The hourly key check (`claudlobby/key_problems.py`, #3400): a provider refused a key a bot needs, the key cannot do what the bot needs, or no level supplies it. One problem is one key at one level. Opened once, on a definite answer only; reminded at 1, 3 and 7 days, then weekly, with its age. Data: `problem`, `key`, `level`, `service`, `result`, `at_fault`, `detail`, `bots`, `since`, `reminders`. The notice `key_problem_recovered` ends it; a key that gets no answer records the notice `key_unverified_reminded` on the same days and never opens one. The manager's session and the alert chat get each message, and the bots it names get the opening and the end |
| `disk_high` | alert | `disk-monitor.sh`: disk usage on the checked mount past its threshold |
| `memory_high` | alert | `fleet-memory-check.sh`: the fleet's memory use against the host's available RAM, past its threshold |
| `memory_thrash` | alert | `plane-host-probe.sh` (the rule is `memory-thrash.py`'s): swap-out stayed over the host's line for its minutes in a row (`state/memory-thrash/lines`), once an episode, naming the largest bots by memory. Raised again each minute while no channel took it |
| `memory_thrash_unarmed` | alert | `plane-host-probe.sh`: the host's thrash line file gives no rule (a name it does not know, a number that is not one, a bound broken), so the swap thrash check does not run until it is fixed; once a bad edit, saying why. No file and `alert = off` raise nothing |
| `undervoltage`, `storage_stall`, `host_health` | alert | `host-health-check.sh`: Pi under-voltage or throttling, an SD/MMC storage stall, or (`host_health`) a finding that is neither |
| `binary_update_failed`, `binary_unrunnable` | alert | `update-claude-code.sh`: the staged `claude` binary failed to install, or the binary the fleet launches cannot run |
| `vault_sync_failed` | alert | `vault-sync.sh`: a scheduled vault sync failed; the job never resolves a conflict |
| `fleet_alert` | fleet-notify | `claudlobby fleet notify --level alert`: the caller's own event name and message ride in its data. A failed fleet job's alert is one, with `job_failed` in its data ([system.yaml schema](../system-yaml-schema.md#a-failed-fleet-job-raises-an-alert), #2522) |
| `unit_failed` | pulse | fleet-pulse: an owned host or fleet unit in the failed state (systemd's `ActiveState=failed`, or a launchd job not running after a non-zero exit), recorded once an episode with what was read. A fleet's own unit is also paged once through the fleet's escalation chat; a host unit pages nobody until a host recipient is declared (#1611). `claudlobby host supervision failed` lists the units failed now (#2532) |
| `compaction_not_proven` | keepalive | keepalive typed `/compact` for the bot's own compaction request and no `compact_boundary` row came within 10 minutes (#1053). Nothing resends: look at the pane first. Data: `request_id`, `sent_at`, `waited_s`, `proof` (what the last read found) |
| `work_resume_failed` | alert | keepalive: a restart cut off the bot's last turn (`start-bot.sh` found `data/.turn-open` at a resumed start), and its one recovery prompt was not submitted: typed but not taken, the pane's send lock was busy, or a keystroke failed. A send refused before anything was typed (the pane went busy, held text, showed a menu or could not be read) puts `data/.interrupted` back for a later idle tick and raises this only when it cannot. A FLEET ALERT, anchored on the fleet; the reason names the bot and the send's exit status. Nothing retries: look at the pane, and if the bot is idle, ask it to check what was in flight and carry on |
| `project_clone_failed` | startup | `start-bot.sh`: a declared project's copy (`projects/<name>`) could not be made, so the bot started without it. Data: `project`, `reason` (`clone_failed`, `not_a_clone` for a path that is a link or not a git clone, `origin_differs` for a clone of another repository, `not_a_shared_repository` for a local origin that is not a bare repository outside the data root). A copy is never deleted, reset or cloned again over: fix or move the path, then restart the bot |
| `public_write_guard_unarmed` | hook | The public-write guard is on, but the host has no term list (`~/.config/claudlobby/public-write-terms`), so it lets each GitHub write it checks through and records this. It does not page; `public-write-guard.py --check` says whether a host is armed |
| `connector_not_started` | connector-launch | A shipped MCP server was not started because a key it cannot work without is empty in the bot's environment (#3399). `connector-launch.py` says so on the server's stderr, which Claude Code shows for a failed server. Data: `server`, `empty` (the key names, never values), `fix`. It does not page. Set the key in the fleet's or the bot's `.env`, then restart the bot. A server started with an empty key it may not need is `connector_key_empty`, and one that fell back to npx `connector_npx_fallback`, both notices |
| `shadow_parity_diverged` | plane | Historical: the plane cutover's shadow recorded it. Nothing records it now; it stays registered so its rows still classify |

> **Where an alert is recorded decides who can read it.** A FLEET ALERT (`alert` source) raised by a fleet job or at a bot's bring-up is anchored on the FLEET's identity (a fleet-level receipt, bot `fleet` in `claudlobby event list`), the pulse-sourced `bridge_down` on the bot's; `event list` reads both, so a type can appear from either. A host job runs with no fleet, so its alerts (`disk_high`, `memory_high`, `memory_thrash`, `memory_thrash_unarmed`, `undervoltage`, `storage_stall`, `host_health`, `binary_update_failed`, `binary_unrunnable`, `vault_sync_failed`) are anchored on the host and appear in no fleet's `event list`, and so is fleet-pulse's `unit_failed` for a host unit (#2532). A bot's `brief` reads only that bot's own rows, so it shows neither kind (#2109). Every FLEET ALERT still reaches a manager's pane and Telegram when it is raised.

> **Severity is the registry's,** `SYSTEM_EVENT_SEVERITY` in `claudlobby/plane/registries.py`, stamped at ingest. `bot_teardown_started` is registered **notice**, not critical: `spin-down-bot.sh` is also the throwaway-canary reaper, so `--critical` would fill with expected noise. Query it explicitly (`claudlobby event list --type bot_teardown_started`).

### Informational

| Type | Source | Meaning |
|------|--------|---------|
| `tool_call` | vitals | Bot used a tool: `tool`, `event` (`PreToolUse` or `PostToolUse`) and `session`, and on a Skill call `skill`, the skill's name as the call gives it (for example `claudna:session`), never the call's arguments. High volume: filter or skip in queries |
| `keepalive_restart`, `keepalive_skip`, `keepalive_reload`, `bridge_heal` | keepalive | A keepalive transition: it restarted a dead session, declined a restart (the session reappeared, a crash loop, a boot in flight), sent an idle bot `/reload-plugins` and `/reload-skills`, or bounced or reset a dark Telegram bridge. The per-tick verdict (BUSY, IDLE, HELD, LIMIT, UNKNOWN) rides the `bot.heartbeat` sample, not an event |
| `bot_session_started` | startup | `start-bot.sh` started a session. `cause`: `watchdog` (keepalive), `operator` (`bot start` or `bot restart`), `rolling`, `weekly`, `update` (the host update's restore), `retry` (systemd retrying a failed start), `boot` (the first start after a reboot) or `unattributed` (none of these could be proved). `conversation`: `resume` or `fresh`. The fleet digest counts them per bot, by cause |
| `usage_limit_hit` | hook | `usage-limit-hook.sh` (StopFailure): a claude.ai usage limit ended the bot's turn. `limit_line` is Claude Code's own line, with the reset time it printed (#996) |
| `keepalive_limit_resume` | keepalive | keepalive's one resume for a limit's reset (`KEEPALIVE_LIMIT_RESUME_ENABLED=1`): `menu` (`confirmed` when it chose "Stop and wait for limit to reset" by its label first, else `none`) and `outcome` (`submitted`, `unsubmitted`, `send-failed`, or why it stopped) |
| `work_resume_prompt` | keepalive | keepalive submitted the one recovery prompt to a bot whose last turn a restart cut off (`data/.interrupted`, written by `start-bot.sh` at a resumed start that found `data/.turn-open`), on its first idle tick that typed nothing else: check what was in flight, then carry on. Data: `outcome` (`submitted`). The fleet digest times the bot's next report from it |
| `compaction_sent` | keepalive | keepalive typed `/compact` for the bot's own compaction request (`bot compact` on itself, `data/.compact-request`) at an idle, empty prompt (#1053): the turn markers say its last turn ended 10 s ago or more, the whole screen shows no running turn, menu or text, and the host compaction slot was free. Data: the request, `sent_at`, the slot's `lease` and `lease_ends_at`, and `guard` (every reading of `compact-guard.py check`) |
| `compaction_proven` | keepalive | The bot's `compact_boundary` row newer than that send: `at`, `trigger`, `pre_tokens`, `post_tokens`; keepalive released the slot |
| `compaction_skipped` | keepalive | A compaction request keepalive did not act on, once per `reason` per request: `request: kept` (a PreCompact hook that refuses, `precompact_hooks_unknown`, `slot_held`, `slot_load`, a fact that moved under the send lock, a plane or transcript it could not read) or `request: dropped` (`request_expired`, `request_unreadable`, `delivered_since_request`, `compacted_since_request`, `new_session_since_request`, `below_floor`) |
| `bot_teardown_started` | spin-down | `spin-down-bot.sh` was invoked on a bot: records the door (`action`), `actor`, `fleet`, `bot_dir`, `expected_return`, and `reason`. Emitted BEFORE the teardown legs run, so it records an intent, not a confirmed outcome — a crash mid-teardown still leaves the record. **Dormant unless the fleet sets `SPINDOWN_RECEIPT_ENABLED=1`**, so an unarmed fleet writes no rows and an empty result means *not armed*, not *no teardowns* |
| `compaction` | compactions | One of a bot's Claude Code compactions: `trigger` (`manual` or `auto`), `pre_tokens` and `post_tokens` (null until the compaction ends) and `session`, at the compaction's own time. The pulse records each `compact_boundary` transcript row once through `claudlobby fleet compactions record` (#2206); `claudlobby fleet compactions record --dry-run` prints what a pass would record now, the boundaries still waiting for a first call and the cursor, and records nothing (#3281); a bot's live context is `context` in `claudlobby --json fleet status` |
| `pane_stuck` | pulse | Bot's pane content unchanged for >5 min |
| `wip_uncommitted` | pulse | Bot has uncommitted changes in a project repo |
| `browser_outside_render` | pulse | A browser has run more than 15 minutes outside a heavy-slot render scope (#2332); `owner` is the bot whose session started it, or null. Pushed to the manager once per browser; the pulse never stops it |
| `bot_subreaper_unavailable` | startup | Linux: a bot session started without its own child subreaper (#2158), or the session failed to start; `data.report` says why. If the session started, its tmux server and every process it orphans re-parent to the user manager that runs every bot: a kill aimed at an orphan's parent could stop them all |
| `bot_subreaper_missing` | pulse | Linux: a live session's tmux server's parent is not a `bot-subreaper` (`data.parent` names it): the subreaper died mid-session or never took its name, or the session started without one, which its start recorded as `bot_subreaper_unavailable`. If it died, or the session started without one, the server and every process the session orphans re-parent to the user manager that runs every bot: a kill aimed at an orphan's parent could stop them all. Recorded on every sweep while it holds, and pushed to the bot's manager once an episode (#2892), the re-notify window included. The push says to read the start's `bot_subreaper_unavailable` first (newest first, and only a row from the session's start counts). If the start recorded one, don't restart: a restart may fail the same way, so send the recorded reason to your manager (to the operator if you are the fleet manager). If the start recorded none, restart the bot at its next safe point. A sweep that reads the session under its subreaper again ends the episode, and so does one that reads the loss with the push off, so turning it back on pushes at the next sweep; one with no live session leaves it open. So a worker whose restart brings no subreaper back is not pushed again before the re-notify window, while the manager's own restart changes where the push goes, so one that brings no subreaper back is pushed again at the next sweep, and after that at most once every half hour. The push about the manager itself posts nothing to the fleet's alert channel, since the manager's own pane can act on it. `OBSERVABILITY_SUBREAPER_PUSH=0` in the bot's `fleet.yaml` env (`bots.<name>.env`, which reaches its `bot.conf`) turns the push off, said on the sweep's stderr each time it holds, and leaves the record. It is a notice, which `event list --critical` and the brief do not show. Restarting the bot gives it a new subreaper, unless its start cannot give it one. |
| `send_miss` | dispatch | A cross-socket tmux send (dispatch, cross-bot nudge) found no live session on the resolved socket — logged breadcrumb, not escalated |
| `job_reenroll_deferred` | notice | Historical notice from the retired fleet setup path: a launchd job could not apply its changed plist while it was running its own enrollment. Kept readable for older Plane records; sealed host activation now owns enrollment. |
| `connector_key_empty` | connector-launch | A bot started an MCP server with a key the server reads but may not need empty (#3399): a fleet's own server, or a shipped one's non-secret key. The server starts. Data: `server`, `empty` (names only), `fix` |
| `connector_npx_fallback` | connector-launch | A bot started an npx MCP server through npx, so an `npm exec` process stays resident beside it, instead of from its pinned copy (#3399). Data: `server`, `package`, `reason`, `fix`. `not installed` is fixed by `claudlobby host cache warm`, which the daily reload also runs when a copy is missing |

## Diagnosis Decision Tree

**Bot is unresponsive:**

1. `tmux -L "$(tmux_socket_for_bot <bot-dir>)" has-session -t <bot>` — is the session alive on its private socket?
2. If no: `systemctl --user status <BOT_SERVICE>` — is the service running?
3. If service failed: `journalctl --user -u <BOT_SERVICE> -n 50` — what killed it?
4. If service running but no tmux: `claudlobby/_runtime_scripts/spin-up-bot.sh <bot-dir>` to re-enroll

**Bot is "stuck" (session alive, not making progress):**

1. `tmux -L "$(tmux_socket_for_bot <bot-dir>)" capture-pane -t <bot> -p | tail -20` — what's on screen?
2. `claudlobby event list --bot <bot> --type activity_stuck` — has fleet-pulse flagged it?
3. If at a permission prompt → the bot needs input
4. If spinner but no tool calls → restart: `systemctl --user restart <BOT_SERVICE>`

**Multiple bots down simultaneously:**

1. `claudlobby event list --critical` — fleet-wide critical events
2. `claudlobby/_runtime_scripts/reconcile-fleet.sh <fleet>` — audit supervision state
3. `claudlobby/_runtime_scripts/reconcile-fleet.sh <fleet> --enroll` — re-enroll orphans
4. Check if a recent `claudlobby generate` changed unit file names without re-enrolling

**Script failures:**

1. `claudlobby event list --type script_error --limit 10` — recent errors
2. Check the `data` field for `script` name, `exit_code`, and `message`
3. Run the failing script manually with `bash -x` for debug trace

## File Locations

| Path | Content | Retention |
|------|---------|-----------|
| `runtime/bots/<bot>/keepalive.log` | Plaintext keepalive state log | Rotated by log-rotate.sh (500 lines) |
| `state/plane/plane.db` | The plane: every event, dispatch, report and heartbeat sample (F18 closure — the per-bot and fleet-root event files are gone); read with `claudlobby event list` / `fleet reports list` / `fleet uptime` / `brief` | Append-only; metric samples aged by `plane prune` (30d) |
| `runtime/bots/<bot>/data/.spawn` | Spawn marker — rewritten by start-bot.sh once it spawns a session; readers use its mtime. It holds the host's boot ID, which the next start compares for equality to tell a start after a reboot. | Transient (current state only) |
| `runtime/bots/<bot>/data/.start-cause` | Why the next start happens, and the boot ID it was written under — written by the supervisor verb just before its call that starts the bot's unit, and removed if that call fails; read and removed by start-bot.sh. | Until the next start |
| `runtime/bots/<bot>/data/.idle` | Idle marker — touched by keepalive.sh on IDLE, cleared on BUSY. Fleet-pulse reads mtime. | Transient (current state only) |
| `runtime/bots/<bot>/data/.unknown` | Unreadable-pane marker — keepalive.sh writes the epoch of the first UNKNOWN tick of a run and re-stamps it on each UNKNOWN tick; every other verdict removes it, and start-bot.sh removes it when a session starts. pane_unknown times the run from it. | Transient (current state only) |
| `runtime/bots/<bot>/data/.last-no-turn` | No-turn marker — touched by keepalive.sh on every tick that sees no turn running (IDLE, HELD or LIMIT, but not a HELD tick whose screen shows a running turn above the box) and never cleared, so once a turn begins it still says when keepalive last saw no turn running. activity_stuck times a stall from the latest of this, `.last-tool-call`, `.observed-since` and `.spawn`. | Transient (current state only) |
| `runtime/bots/<bot>/data/.last-tool-call` | Tool-call marker — touched by bot-vitals.sh on every hook. Stale mtime, a stale `.last-no-turn` and no `.idle`, on a bot keepalive watches = activity_stuck candidate. | Transient (current state only) |
| `runtime/bots/<bot>/data/.observed` | Watch stamp — touched by keepalive.sh on every tick that settles a verdict on a live session, whatever the verdict. activity_stuck is judged only while it is within `KEEPALIVE_ACTIVE_WINDOW_S`; a live, supervised bot on which it goes stale is named in `keepalive_silent`. | Transient (current state only) |
| `runtime/bots/<bot>/data/.observed-since` | Watch start — touched by keepalive.sh on its first watched tick, and again only on the first after a silence longer than `OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD`, so a late tick never restarts a stall. activity_stuck charges no stall from before it. | Transient (current state only) |
| `runtime/bots/<bot>/data/.turn-ended` | Turn-end marker — touched by turn-marker.sh on every `Stop` and `StopFailure`: when the bot's last turn ended. A typed `/compact` runs no `Stop` | Transient (current state only) |
| `runtime/bots/<bot>/data/.turn-input` | Turn-input marker — touched by turn-marker.sh on every `UserPromptSubmit`: when input last reached the bot (a message queued behind a running turn stamps it when typed). A typed `/compact` runs none | Transient (current state only) |
| `runtime/bots/<bot>/data/.turn-open` | Turn-open flag — created by turn-marker.sh on `UserPromptSubmit` and by bot-vitals.sh on `PreToolUse`, removed by turn-marker.sh on `Stop` and `StopFailure` and by `claudlobby bot interrupt` once its Escape is submitted (a cancelled turn runs no `Stop`; an Escape pressed by hand in an attached pane leaves it); its presence, never its time, says a turn is open. keepalive's compaction types no `/compact` while it is present (`turn_open`). `start-bot.sh` reads it before a session starts and removes it on every start | Until the turn ends or the next start |
| `runtime/bots/<bot>/data/.interrupted` | A recovery prompt owed — written by `start-bot.sh` at a resumed start that found `.turn-open` (a restart cut off the last turn), removed by a fresh start. keepalive removes it on the bot's first idle tick that typed nothing else, then sends the one prompt (`work_resume_prompt`, or `work_resume_failed`); a send refused before anything was typed puts it back | Until that prompt is sent or fails |
| `runtime/bots/<bot>/data/.compact-request` | The bot's pending request for its own compaction (`bot compact` on itself): one JSON line, `requested_epoch` its age; keepalive takes it away when it types `/compact` or ends it | Until acted on, at most 2 h |
| `runtime/bots/<bot>/data/.compact-sent` | keepalive's `/compact` waiting for its proof: send epoch, slot lease, request; removed at `compaction_proven` or `compaction_not_proven` | At most 10 min |
| `runtime/bots/<bot>/data/.compact-skipped`, `.compact-guard-cache` | The reasons already recorded for the pending request (one `compaction_skipped` each), and the Claudron engine version read for it | Until the request ends |
| `state/fleet-state.json` | Per-bot current status + task | Persistent |
| `state/pulse/<fleet>.pulse-summary.txt` | Last fleet-pulse human-readable output | Overwritten each run |
| `state/pulse/<bot>.pane_hash` | Pane change detection markers | Persistent |
| `state/pulse/<fleet>.<bot>.unwatched`, `<fleet>.keepalive_silent.named` | When fleet-pulse first saw a live, supervised bot unwatched by keepalive (removed once keepalive watches it again), and the bots the open `keepalive_silent` episode names | Until the bot is watched again / the episode ends |

## Configuration

Event behavior is controlled via `fleet.yaml` `observability:` block, which lands in each bot's `bot.conf`:

| Env var | Default | Meaning |
|---------|---------|---------|
| `OBSERVABILITY_PULSE_INTERVAL` | 300 | Seconds between fleet-pulse runs |
| `OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD` | 1800 | Seconds before flagging activity_stuck |
| `OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD` | 600 | Seconds a live, supervised bot may go unwatched by keepalive before `keepalive_silent` names it; `0` turns that alert off, and a value that is not a number reads as 600. keepalive reads it too: only a silence longer than this between its watched ticks starts a new watch (`.observed-since`), and there `0` reads as 600. Set it per bot in `bots.<name>.env`: the `observability:` block does not compose it |
| `OBSERVABILITY_DISPATCH_DEADLINE` | 86400 (24h) — the `system.yaml` tier, the composer constant and the door's fallback all | Seconds before flagging overdue_dispatch; `0` = open-ended, no deadline minted |
| `OBSERVABILITY_BRIDGE_DOWN_GRACE` | 300 | Seconds of post-(re)start grace before an actionable `bridge_down` fires (avoids flagging a poller still coming up after a restart) |
| `OBSERVABILITY_BRIDGE_HEAL` | 0 (off) | Tier-2 Telegram-bridge self-heal gate. When `1`, `keepalive.sh` bounces a bot whose poller is verified-dark on an **idle** tick — the only respawn, since the `bun server.ts` poller is an MCP stdio child of `claude` — reusing the same restart ladder as the dead-session watchdog. The `.spawn` grace spaces retries; `BRIDGE_HEAL_MAX_ATTEMPTS` caps them, then it escalates once and stops. `no_token`/`unknown`/`no_handle` never bounce. **Ships OFF**: enabling the bounce fleet-wide is gated on the production bounce→recovery telemetry (issue #453 Fork F6b). Enable via a bot/fleet `env:` entry once the gate clears |
| `BRIDGE_HEAL_MAX_ATTEMPTS` | 3 | Max bridge-heal bounces before `keepalive.sh` stops and escalates once (F3 escalate-only); the bot still serves tmux dispatch throughout. Only consulted when `OBSERVABILITY_BRIDGE_HEAL=1` |
| `RC_READY_TIMEOUT_S` | 200 at package defaults (derived, not flat) | Seconds `start-bot.sh` waits for the Telegram poller's `bridge_state=up` (session-scoped) before logging TIMEOUT and emitting `rc_timeout`. Composed since #1573 — from `host.boot.mcp_timeout_ms` via `BootPolicy` (`max(90, mcp_timeout_ms // 1000 + 20)`), **not** from this `observability:` block. `bot.conf`'s composed value wins whenever the key is present; the bare `90` env fallback fires only for an un-regenerated `bot.conf` that predates the key (F4). Lower `host.boot.mcp_timeout_ms` (or the env fallback, pre-regenerate) only to exercise the TIMEOUT path in tests, or raise it for slow hosts |
