# system.yaml — schema reference

`system.yaml` is the first config tier — **HOW the platform runs**
(`fleet.yaml` = WHO the bots are, `projects.yaml` = WHAT the work is; see
those docs for the other two tiers). Unlike the other two, it is
**package-owned, not fleet-owned**: the live file is `claudlobby/system.yaml`,
shipped inside the compositor install. There is no per-fleet overlay copy —
every fleet on a host reads the same file, from the same install.
Read it there, but **do not copy it into a fleet** the way you would
`fleet.yaml.example` or `projects.yaml.example`: editing it changes the shared
install itself, which affects every fleet that install serves.

Composed by the managed Git update — unconditionally, on every run, for any
fleet (see [Composition & enrollment](#composition--enrollment)). After an edit of the host's override,
`claudlobby host update apply` enrolls those host and fleet units together
([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)). A first fleet is prepared with `fleet setup --plan-only`, and ordinary
`fleet setup` dispatches; see [Getting started](getting-started.md). Validation is partial; the fleet validator and host switch table cover different
parts of the configuration. See [Validation & visibility](#validation--visibility).

## Top-level shape

```yaml
host:                          # host-global singletons -- one instance per host,
  jobs:                        # fixed `claudlobby-<name>` unit identity, NOT layered
    <job-name>:                # through any fleet.yaml merge (see "Dormancy" below)
      script: "$CLAUDLOBBY_NATIVE_DIR/<script>.sh" # required; packaged scripts ($CLAUDLOBBY_CLI for CLI jobs)
      schedule: "<systemd OnCalendar expr>"        # calendar-style scheduling
      interval: <seconds>                          # OR: fixed-interval scheduling
      type: oneshot                                # systemd Type= (default: oneshot)
      persistent: true | false                     # systemd Persistent= (default: false)
      randomized_delay: <seconds>                  # systemd RandomizedDelaySec= (default: 0)
      slot: true | false                           # calendar jobs: a minute later per fleet (default: false)
      enroll: true | false                         # dormancy -- semantics differ by shape, see below
      unit: service                                # marks a RESIDENT service instead of a timer

  boot:                        # boot admission/readiness policy -- one set per
                               # host; see "host.boot" below (#1573)
    admission_slots: auto | <n>
    admission_wait_max_s: <seconds>
    mcp_timeout_ms: <milliseconds>
    plugin_update_once_per_boot: true | false

defaults:                      # per-fleet defaults -- mirrors fleet.yaml's `defaults:` shape,
                                # merged UNDER it (system < fleet < bot)
  hooks:                       # same shape as fleet.yaml defaults.hooks / bots.<name>.hooks
    <EventName>:
      - command: "$CLAUDLOBBY_NATIVE_DIR/<script>.sh"
        matcher: <tool-pattern>                    # omit for all tools
        timeout: <seconds>                         # optional

  observability:               # the same fields as fleet.yaml bots.<name>.observability
    pulse_interval: <seconds>
    activity_stuck_threshold: <seconds>
    dispatch_deadline: <seconds>

  jobs:                        # fleet-level timer jobs -- same entry shape as host.jobs.<name>,
    <job-name>:                 # minus `unit: service` (host-only; see below)
      script: "$CLAUDLOBBY_NATIVE_DIR/<script>.sh"
      schedule: "<systemd OnCalendar expr>"        # OR interval / interval_from
      interval_from: "observability.<field>"       # dynamic interval from the merged config
      type: oneshot
      enroll: true | false                         # fleet opts in/out via fleet.yaml, see below
```

There is no third top-level key. In particular, **there is no `defaults.protocols` or
`defaults.guardrails`** — see [`fleet.system_defaults` — what it gates, from this
side](#fleetsystem_defaults--what-it-gates-from-this-side) for why, if you came here
expecting one.

## Job entry fields

The same entry shape is shared by `host.jobs.<name>` and `defaults.jobs.<name>`,
built by one emitter (`_write_timer_units` in `composer.py`) for both:

| Field | Type | Applies to | Default | Meaning |
|---|---|---|---|---|
| `script` | string | both | required | Command to run. Shipped jobs anchor on `$CLAUDLOBBY_NATIVE_DIR` (scripts) or `$CLAUDLOBBY_CLI`. A raw absolute path fails the same L1 source guard `generate` enforces on every compose source (`path_audit.denied_source_paths`) — anchor it (`$CLAUDLOBBY_ROOT` for a file of your own) or the job fails to compose. |
| `schedule` | string | both | — | A systemd `OnCalendar` expression (e.g. `"*-*-* 04:00:00"`, `"Sun *-*-* 04:30:00"`) — **not 5-field cron**, the same dialect as `fleet.yaml`'s `sweep.schedule` / `briefing.slots`. Takes priority over `interval`/`interval_from` when present. |
| `interval` | int (seconds) | both | `300` | Fixed-interval scheduling, used when neither `schedule` nor a resolvable `interval_from` is present. An interval of whole minutes that divides an hour, or of whole hours that divides a day, emits systemd `OnCalendar=` anchored to the clock (see `startup_delay`); any other emits `OnActiveSec=<startup_delay>`/`OnUnitActiveSec=<interval>`. launchd gets `StartInterval` either way. |
| `startup_delay` | int (seconds) | both | `interval`, at most `900` | Where an interval job runs in its cycle, or when it first runs. **Anchored** (an interval of whole minutes that divides an hour, or of whole hours that divides a day, #1654): the unit is `OnCalendar=` in UTC with `AccuracySec=1`, at `startup_delay` into each cycle counted from 00:00 UTC, rounded down to the minute, plus one minute for each slot before its own, at its own second of the minute. The minute splits into one band of seconds per slot: every fleet under `local/` in the sorted overlay order the boot ladder uses, then the host's jobs (with four fleets, 12 s each: keepalive at :00, :12, :24 and :36, the host probe at :48). Each of the owner's anchored jobs takes its own second in its band, the shortest interval first, so no two units on a host are due in the same second while a band holds all its owner's jobs. With N fleets a band is 60 // (N + 1) s: past four fleets, two fleets' copies of a job are due 10 s apart or less. A fleet outside `local/` (root mode) takes slot 0. The first run after any start, an activation included, is the unit's next point, and a missed run is never caught up. Each run is due at its own point, so a late start (a stalled user manager has started one up to 23 s late) delays only that run. Measured on a four-core host over two paired hours: five copies 12 s apart kept five separate 10 s windows on all 120 ticks this way, while the same copies counted from their last start (`OnUnitActiveSec=`, even with `AccuracySec=1`) merged two of them within 75 minutes, because every start pulled early by a wake of the user manager, or delayed by load, moves all later ticks. **Not anchored:** the first run, counted from the timer's own start (systemd `OnActiveSec=`), plus a first-run slot of a step (the shorter of the interval and 150 s, divided by the number of fleets plus one) per slot; later ticks count from the last start (`OnUnitActiveSec=`) and lose the slot. A plain timer restart keeps that start, so an overdue job runs at once; replacing the units counts every first run from its last daemon-reload, and every daemon-reload re-arms the first-run delay of a waiting timer. Never `OnBootSec=`/`OnStartupSec=`: systemd.timer(5) fires a timer at once when that point is already past. launchd has neither a slot nor a separate first-run delay, a known asymmetry: `StartInterval` with no `RunAtLoad` first runs one interval after load. |
| `interval_from` | string, `"observability.<field>"` | `defaults.jobs` only | — | Reads `<field>` from the **merged** `observability` config at compose time, so a fleet's own `observability.pulse_interval` override propagates to the timer. **Inert on `host.jobs`**: `compose_host_timers` resolves schedules against an empty config (`_resolve_timer_schedule(cfg, {}, host_slot)`), so `interval_from` on a host job silently falls back to `interval`/300 rather than erroring. Today only `fleet-pulse` uses it. |
| `type` | string | both | `"oneshot"` | Passed through verbatim as the systemd `[Service] Type=`. Not validated against a known set — every shipped job uses `oneshot`. |
| `persistent` | bool | both | `false` | systemd `Persistent=true` — catches up a missed calendar run after downtime. An anchored interval job never emits it: at an activation it would run every missed job at once (#2059). No launchd equivalent; plists silently ignore it. |
| `randomized_delay` | int (seconds) | both | `0` | systemd `RandomizedDelaySec=` — start jitter, used to desync calendar jobs across multi-fleet hosts hitting one shared resource (e.g. a daily job against one provider's API). Not for interval jobs: on an anchored one it delays each run and can move it into another unit's second; on one that keeps `OnUnitActiveSec=` each tick counts from the last start, so it lengthens the cadence, and with `FixedRandomDelay=` each unit gets a period of its own. The slots (see `startup_delay`) are what spread interval jobs on one host. They can't tell two hosts apart, so `vault-sync`, whose hosts share a remote, keeps a delay. No launchd equivalent. |
| `slot` | bool | both | `false` | Calendar jobs: runs this copy in its owner's slot, in the order `startup_delay` describes. The first slot keeps the declared time, each later one runs a minute after the one before it, and the host's jobs take the slot after the last fleet's, so each copy is due in its own minute and, at the default `AccuracySec=60`, starts within it. launchd's copies move too. Only one plain time of day (`HH:MM` or `HH:MM:SS`) moves, and only within its day: any other expression, or a copy that would pass midnight, keeps its declared form. Inert on an interval job. Today `reload-fleet` and `connector-copies` declare it. |
| `enroll` | bool | both | shape-dependent | Dormancy control. **The enforcement mechanism, and even the default polarity, differ by scope and shape** — see [Dormancy](#dormancy-enroll-semantics-differ-by-scope). Do not assume it behaves the same everywhere in this file. |
| `unit` | string | `host.jobs` only | — | `"service"`, or `"updater"` for `update-restart-notice` alone — see below for both. Declaring it under `defaults.jobs` has no effect; `compose_fleet_timers` never reads it. |

### Scheduling caveat: launchd only sees the first `HH:MM`

`schedule:`'s systemd `OnCalendar` dialect is translated to launchd's
`StartCalendarInterval` by a single regex, `re.search(r"(\d{1,2}):(\d{2})",
expression)`, that pulls the first `HH:MM`-shaped substring anywhere in the
string, plus (separately) a single leading weekday name if present
(`composer.py`, the `_write_timer_units` plist branch). Two consequences worth
knowing before you write a `schedule:`:

- A weekday **range or list** (`Mon..Fri`) has no launchd equivalent and falls
  back to firing daily — only a single leading weekday (`Sun *-*-* …`) is
  mapped.
- A **wildcard-hour** expression degrades silently. The regex has no concept
  of the hour field being a wildcard. From the hourly `"*-*-* *:00:00"` it
  takes the **minute:second** pair `00:00`, so the plist fires once a day at
  midnight. `"*:0/15"` has no `HH:MM` match, so its plist falls back to once a
  day at 06:00. Use `interval:` (which becomes `StartInterval`) for anything
  that needs to fire more often than daily. Every packaged job does: a test
  refuses a packaged `schedule` that names more than one time of day.

## Defaults: the rule

**A job or door is ON by default unless it deletes data, spends money,
mutates operator source, or sends outbound to people at scale.** Whatever
stays opt-in is NAMED where the operator looks — `claudlobby host doctor`'s
`switches` rung, `claudlobby plane doctor`'s plane-scoped subset, and the
switch table in `claudlobby host doctor` — each with the one
line that arms it.

The rule is not caution about defaults; it is that **a behavior nobody can
see is a behavior nobody has.** A dozen doors here shipped dormant, each for
a defensible local reason, and the composite was a system whose advertised
workflow — a dispatch carries a deadline, the manager is re-checked on a
schedule, it acts or escalates, the operator answers one question, the row
closes — ran nowhere unless an operator had read a dozen source comments and
armed a dozen flags.

Every knob is declared once, in `claudlobby/switches.py`, and each surface
derives from it: the composer's `Environment=` arming tables, the validator's
dead-flag warning, the three rendered tables. **A `*_ENABLED` key in one of
claudlobby's own namespaces that no switch claims is reported as a DEAD flag
by `claudlobby config validate`** — so a door deleted tomorrow warns about its
leftover flag without anyone maintaining a list.

<!-- BEGIN GENERATED: switches -->
<!-- Generated from claudlobby/switches.py — do not hand-edit. Regenerate: claudlobby host doctor --switches --markdown -->

| Switch | Ships | Scope | Carrier | Flip it with |
|---|---|---|---|---|
| `boot-brief` | **off** — standing context per session; rollout operator-held pending ratified cost | door | fleet.yaml | bots.<bot>.brief.on_start: true in fleet.yaml, then claudlobby host update apply |
| `boot-capture` | **off** — no deployment gate — claudlobby/_runtime_scripts/ is read on demand per use, so the pull that delivers it is in force on every bot at once and nothing can be staged ahead. Enrollment is the only canary available; flip it on once one host has run it through a real boot | host job | system.yaml enroll | host.jobs.boot-capture.enroll: true in this host's override, ~/.config/claudlobby/system.yaml (host jobs bypass the fleet merge), then claudlobby host update apply |
| `boot-capture-stamp` | **off** — no deployment gate, and more sharply than boot-capture: this half has no enrollment step at all, so a root pull reaches every bot start immediately | door | fleet.yaml env: → bot.conf | BOOT_CAPTURE_ENABLED=1 in fleet.yaml bots.NAME.env: (then claudlobby host update apply; the bot reads it at its next start) |
| `claude-staged-update` | **off** — no deployment gate — it changes which claude binary every bot on the host launches, and claudlobby/_runtime_scripts/ is read on demand, so a root pull would move the whole host at once. Armed per host, on the operator's say-so, after the rehearsal (harness/rehearse-staged-claude-update.sh) | door | host/root .env | CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED=1 in the host or root .env |
| `claudna-harvest` | **off** — model spend (summaries) and draft-note writes through claudron capture | door | fleet.yaml bots.<bot> → published composition | bots.<bot>.claudna.harvest: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA host update apply (recorded when the bot's next session opens: bot.conf is read at session start); widen to defaults.claudna.harvest once it has run clean |
| `claudna-precompact-reflect` | **off** — it blocks: clauDNA's PreCompact hook refuses every other compaction until /claudna:capture runs, and nobody at a bot's pane runs it (#941) | door | fleet.yaml bots.<bot> → published composition | bots.<bot>.claudna.precompact_reflect: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA host update apply (from the bot's next session: bot.conf is read at session start); widen to defaults.claudna.precompact_reflect once it has run clean |
| `claudna-session-summary` | **off** — model spend (one Haiku call per sealed segment, in the background of the bot's session) | door | fleet.yaml bots.<bot> → published composition | bots.<bot>.claudna.session_summary: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA host update apply (recorded when the bot's next session opens: bot.conf is read at session start); widen to defaults.claudna.session_summary once it has run clean |
| `code-audit-sweep` | **off** — model spend + outbound GitHub issues | fleet job | fleet.yaml | sweep.enabled: true in fleet.yaml (plus owner_bot and repos), then claudlobby host update apply |
| `heavy-slot` | **off** — no deployment gate: a composed hook is live on every bot the next generate composes it for (#1310), with no restart in between, and this one rewrites the bot's heavy commands, so the manifest is the only place one bot can go first | composition | fleet.yaml bots.<bot> → published composition | bots.<bot>.heavy_slot: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA host update apply (Git update can restart enrolled bots; the deny then binds on the next tool call); widen to defaults.heavy_slot once it has run clean |
| `keepalive-limit-resume` | **off** — no deployment gate: claudlobby/_runtime_scripts/ is in force on every bot at publication, and this door types into a bot's pane, so one armed bot is the only canary | door | fleet.yaml env: → bot.conf | KEEPALIVE_LIMIT_RESUME_ENABLED=1 in fleet.yaml bots.NAME.env: (then claudlobby host update apply; the bot reads it at its next start) |
| `manager-checkin` | **off** — model spend — one manager turn per idle beat — and it injects into a live session | fleet job | fleet.yaml | defaults.jobs.manager-checkin.enroll: true in fleet.yaml, then claudlobby host update apply |
| `mcp-package-probe` | **off** — reaches the NETWORK on a compose. Planning must stay offline and fast by default, and a registry outage must never be the reason a fleet cannot compose. The offline half of the check (is the package pinned?) is unconditional and needs no flag | composition | fleet .env | CLAUDLOBBY_MCP_PROBE_ENABLED=1 in the fleet-tier .env |
| `plane-owner` | **off** — private write-capable endpoint can spend model budget and mutate operator configuration | host service | system.yaml enroll | host.jobs.plane-owner.enroll: true in this host's override, ~/.config/claudlobby/system.yaml (host jobs bypass the fleet merge) (plus tailscale and optional origin, socket and workspace origins), then claudlobby host update apply |
| `public-write-guard` | **off** — no deployment gate: a composed hook is live on every bot the next generate composes it for (#1310), with no restart in between, and this one refuses GitHub writes, so the manifest is the only place one bot can go first | composition | fleet.yaml bots.<bot> → published composition | bots.<bot>.public_write_guard: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA host update apply (Git update can restart enrolled bots; the deny then binds on the next tool call); widen to defaults.public_write_guard once it has run clean |
| `shared-config-isolation` | **off** — restricts access to shared host resources used by running bots; enable for one canary bot before widening the manifest default through Git update | composition | fleet.yaml bots.<bot> → published composition | bots.<bot>.isolation.shared_config: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA host update apply (Git update can restart enrolled bots; the deny then binds on the next tool call); widen to defaults.isolation.shared_config once it has run clean |
| `update-siblings` | **off** — mutates operator source | host job | system.yaml enroll | host.jobs.update-siblings.enroll: true in this host's override, ~/.config/claudlobby/system.yaml (host jobs bypass the fleet merge), then claudlobby host update apply |
| `vault-sync` | **off** — commits and pushes the vault on every host it runs on — mutates operator source, and a second host arming it before the first has run a week doubles the blast radius of a bad sync rather than halving the risk | host job | system.yaml enroll | host.jobs.vault-sync.enroll: true in this host's override, ~/.config/claudlobby/system.yaml (host jobs bypass the fleet merge), then claudlobby host update apply |
| `weekly-worker-restart` | **off** — bounces live worker sessions (context is the thing this system exists to keep) | fleet job | fleet.yaml | defaults.jobs.weekly-worker-restart.enroll: true in fleet.yaml, then claudlobby host update apply |
| `worker-unassigned` | **off** — pages the manager about the assignment loop and has no rate guard beyond the debounce | door | fleet.yaml env: → bot.conf | OBSERVABILITY_UNASSIGNED_CHECK=1 in fleet.yaml bots.NAME.env: (then claudlobby host update apply; the bot reads it at its next start) |
| `pane-send-chunking` | **on** | door | fleet.yaml env: → bot.conf | PANE_SEND_CHUNK_BYTES=0 in fleet.yaml bots.NAME.env: (then claudlobby host update apply; the bot reads it at its next start) |
| `plane-daemon` | **on** | host service | system.yaml enroll | host.jobs.plane-daemon.enroll: false in this host's override, ~/.config/claudlobby/system.yaml; removing an existing native consumer is currently refused by Git update |
| `plane-expire` | **on** | host job | host/root .env | PLANE_EXPIRE_ENABLED=0 in the host or root .env |
| `plane-host-probe` | **on** | host job | system.yaml enroll | host.jobs.plane-host-probe.enroll: false in this host's override, ~/.config/claudlobby/system.yaml; removing an existing native consumer is currently refused by Git update |
| `plane-prune` | **on** | host job | host/root .env | PLANE_PRUNE_ENABLED=0 in the host or root .env |
| `plane-recording` | **on** | door | fleet .env | PLANE_EMIT_DISABLED=1 in the fleet-tier .env — the ruled harness exemption; silences EVERY door at once |
| `plane-view` | **on** | host service | system.yaml enroll | host.jobs.plane-view.enroll: false in this host's override, ~/.config/claudlobby/system.yaml; removing an existing native consumer is currently refused by Git update |
| `registry-scan` | **on** | composition | fleet .env | none — first-fleet initialization refuses PLANE_EMIT_ENABLED=0 in the fleet-tier .env; an ordinary update with it leaves the recorded rows as they are |
| `session-export` | **on** | fleet job | fleet .env | SESSION_EXPORT_ENABLED=0 in the fleet-tier .env |
| `spindown-receipt` | **on** | door | fleet.yaml env: → bot.conf | SPINDOWN_RECEIPT_ENABLED=0 in fleet.yaml bots.NAME.env: (then claudlobby host update apply; the bot reads it at its next start) |
| `task-recheck` | **on** | fleet job | fleet .env | TASK_RECHECK_ENABLED=0 in the fleet-tier .env |
| `update-restart-notice` | **on** | host job | system.yaml enroll | host.jobs.update-restart-notice.enroll: false in this host's override, ~/.config/claudlobby/system.yaml, then claudlobby host update apply; its end removes the unit |

<!-- END GENERATED: switches -->

An operator can request a single `claudlobby host update siblings --dry-run` or
`claudlobby host update siblings` without enrolling the weekly timer. Scheduled
execution still requires the host override and selected unit. `claudlobby host
update runtime` requests one binary update using the host/root staged-update
switch; the native updater verifies the resulting binary and restarts no bot.
The siblings preview may fetch remote tags and refs, but does not merge a
checkout or send movement notices.

Run `claudlobby host doctor --switches` for the live version of this table with
each row's current state and the tier that set it.

**Two flips are worth their own sentence.** `plane-prune` DELETES, which the
rule reserves for opt-in — but what it deletes is raw per-minute metric
samples past the 30-day incident-join window, and `tool_call` and
`wip_uncommitted` events of the same age, the great bulk of all events. The
ledger and every other event are out of reach, and a backlog of old events goes
only after a checked copy of the record is saved. That is the retention an
operator already assumes is happening and the reason the per-minute host probe
is safe to ship on. The window stays the knob. And `weekly-worker-restart` matches none of the four categories yet
stays off: it bounces live worker sessions, and durable context is the thing
this system exists to keep — the fifth category, stated rather than smuggled.

**Polarity.** A flag with an ON default is an **opt-out**: only an exact `0`
disarms it, and the door then no-ops **loudly**, so a disabled reaction shows
up in the journal of the host it is disabled on rather than reading as a
broken timer. An empty assignment (`export FLAG=`) wins at its tier (#1213)
but is not a `0`, so it leaves the door on — the shell gates, the composer and
the rendered table all read it that way.

## `host.jobs` — the current roster

| Job | Schedule | `persistent` | `randomized_delay` | `enroll` |
|---|---|---|---|---|
| `claude-update` | `*-*-* 04:00:00` | true | 600s | *(absent — enrolled)* |
| `notify-behind` | `*-*-* 08:00:00` | true | 600s | *(absent — enrolled)* |
| `update-siblings` | `Sun *-*-* 04:30:00` | true | 300s | `false` |
| `plane-daemon` | — (`unit: service`) | — | — | `true` |
| `plane-view` | — (`unit: service`) | — | — | `true` |
| `plane-prune` | `*-*-* 05:15:00` | true | 600s | *(absent — enrolled)* |
| `plane-expire` | `*-*-* 05:30:00` | true | 600s | *(absent — enrolled)* |
| `plane-host-probe` | every 60s | — | — | *(absent — enrolled)* |
| `disk-monitor` | `*-*-* 05:00:00` | true | 600s | *(absent — enrolled)* |
| `fleet-memory-check` | `*-*-* 05:30:00` | true | 600s | *(absent — enrolled)* |
| `orphan-browser-reaper` | `*-*-* 05:45:00` | true | 600s | *(absent — enrolled)* |
| `host-health-check` | every 3600s | — | — | *(absent — enrolled)* |
| `vault-sync` | every 900s | — | 120s | `false` |
| `plane-owner` | — (`unit: service`) | — | — | `false` |
| `boot-capture` | every 30s | — | — | `false` |
| `update-restart-notice` | at each start of the computer (`unit: updater`) | — | — | `true` |

What each script does is documented in the root `CLAUDE.md`'s "Key lifecycle
scripts" table — this doc covers the config shape, not the script bodies.

### `unit: service` — resident host services

A job with `unit: service` is a long-lived, supervision-restarted process
(`plane-daemon`, the observable plane's ingest daemon, `plane-view` and the
opt-in `plane-owner`) rather than a scheduled timer. `script` and `enroll` apply,
and `plane-owner` also reads `origin`, `tailscale`, `tailscale_socket`, `socket`,
`workspace_issuer` and `workspace_origin` (without `origin` it serves this
computer's own name on Tailscale) — the
scheduling fields (`schedule`, `interval`, `interval_from`, `type`,
`persistent`, `randomized_delay`) are not read by the service emitter
(`_write_service_units`). Composed as systemd `Type=simple` +
`Restart=always` + `RestartSec=5` with **no `.timer` unit at all**; launchd
gets `RunAtLoad` + `KeepAlive`, plus `StandardOutPath`/`StandardErrorPath` at
`<root>/state/<job>.log` — launchd sends an unredirected service's stdio to
`/dev/null`, and the ingest daemon's stale-exit line (#1485) is the only
record that exit leaves, so on macOS a relaunch loop was otherwise invisible;
systemd needs no equivalent because the journal already has it. The Git update
enrolls the service through the native supervisor adapter; it has
no `.timer` sibling. On macOS the same update enrolls the service plist.

Arming (`enroll: true`, then `claudlobby host update apply`) uses the
managed Git updater. Removing an already-declared native consumer is currently
refused; changing `enroll` to `false` is not a supported teardown recipe.

### `unit: updater` — the notice of a restart

`update-restart-notice` tells the alert chat that the computer restarted in the
middle of a host update. An update stops every unit that the composer makes and
moves it away, so the composer makes none of this one (`composed_host_jobs`,
`claudlobby/config.py`). The end of an update puts the unit in beside the
updater's own job, or takes it away (`set_restart_notice`,
`claudlobby/update_job.py`), but only once everything is back: after an update
that left something down, the unit stays as it was until `claudlobby host update
continue` or the next update has brought it back. `enroll` is its only setting: `false`, then
`claudlobby host update apply`, removes the unit, and no later update brings it
back. No other job can have this unit. `claudlobby host job run` refuses it,
because it runs by itself when the computer starts.

### `host.boot` — boot admission and readiness policy

Host-scoped exactly like `host.jobs` above — one set of values per host, not
layered per fleet (`load_host_boot()`, `claudlobby/config.py`). Read by
`resolve_boot_policy` (`claudlobby/boot.py`, #1573) into a `BootPolicy`
computed once per bot at compose time, and rendered into that bot's
`bot.conf`:

| Key | Default | Meaning | `bot.conf` line |
|---|---|---|---|
| `admission_slots` | `"auto"` — derives `clamp((cpu_count or 1) // 4, 1, 4)` from the host's own CPU count (a host that cannot report one is treated as single-core) | How many bots may run their MCP-startup phase at once | `BOOT_ADMISSION_SLOTS=` |
| `admission_wait_max_s` | `1200` | Seconds a queued bot waits for a slot before giving up | `BOOT_ADMISSION_WAIT_MAX_S=` |
| `mcp_timeout_ms` | `180000` | Claude Code's own MCP-server-startup timeout, in milliseconds | `export MCP_TIMEOUT=` — the one key of the six Claude Code itself reads out of the environment |
| `plugin_update_once_per_boot` | `true` | Whether `claude plugin update` runs at most once per (boot epoch, plugin) rather than on every start | `BOOT_PLUGIN_UPDATE_ONCE=` (`1`/`0`) |

Every key above has a package default, so a host that declares no `host.boot`
block at all (`{}`) still resolves a fully-populated policy — nothing needs
configuring. `priority` and `ready_timeout_s` are **not** `host.boot` keys:
`priority` (0 = manager, 1 = worker) comes from the fleet's own manager set
(`fleet.manager_bots()`), and `ready_timeout_s` is always derived from
`mcp_timeout_ms` (`max(90, mcp_timeout_ms // 1000 + 20)` — 200s at the
default above, so the readiness ceiling can never be shorter than the
MCP-startup timeout it waits on). They become `BOOT_PRIORITY=` and
`RC_READY_TIMEOUT_S=` respectively.

## This host's override: `~/.config/claudlobby/system.yaml`

`claudlobby/system.yaml` is package-owned, so a host-local change to it (arming,
disarming or pausing a host job) makes the install's tree dirty, and a pull then
has to carry the edit or refuse (#1251). A host changes its host jobs in its
override instead, outside every tracked tree:

```yaml
# ~/.config/claudlobby/system.yaml
host: { jobs: { claude-update: { enroll: false } } }
```

then apply it with `claudlobby host update apply` and inspect it
with `host update status` ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)).
`$CLAUDLOBBY_HOST_SYSTEM_YAML` names another file. `config.load_host_jobs` applies it:

- **Merged per job and per field.** A job the override does not name keeps its
  packaged config, and a field it does not name keeps its packaged value. An
  override that arms one job leaves every other job as shipped.
- **`host.jobs` and `host.unit_prefix` only.** Fleet defaults stay in `fleet.yaml`: a host that could
  rewrite them would compose a fleet differently from its twin, with nothing in
  the fleet to say so.
- **Refused, not skipped, when it cannot mean what it says** — a file that does not
  parse, any key but `host.jobs` or `host.unit_prefix`, a field no host job has (a misspelt `enrol`),
  or an `enroll` that is not `true`/`false` (the composer enrolls a timer on
  anything but a literal `false`). A skipped pause re-enrolls the job it paused.
- **A job this install does not ship is logged and ignored**, with the nearest
  name it does ship: the file outlives the install it was written against, and a
  pull that retires a job must not stop every `host-timers` run.

`host.unit_prefix` defaults to `claudlobby`, preserving labels such as
`claudlobby-plane-daemon`. A private same-user host can set a distinct
1–48 character ASCII prefix (letter first, then letters, digits or hyphens),
for example `host: { unit_prefix: canary1747 }`, to give every host job a
different native label. Set `CLAUDLOBBY_HOST_SYSTEM_YAML` to that private
override for the update that composes the host units; generated host units carry the path
so later CLI job invocations resolve the same namespace. A browser-set-up installation's
stable CLI (`~/.local/share/claudlobby-browser/install/bin/claudlobby`) names its family's
`host-policy/system.yaml` itself when the variable is unset; an explicit value wins.
That default counts as the explicit owned host override the owner-service setup
commands require. The retired
`host activate` discovery used `claudlobby-*` and did not enroll custom
prefixes; it is not an instruction path.

Keep the reason with the change, as a YAML comment beside it: who, why, and what
ends it (#865).

## Dormancy: `enroll` semantics differ by scope

This is the field most worth getting right before touching it, because the
enforcement mechanism — and even which value counts as the default — is
**not** the same across the three places `enroll` appears:

| Scope / shape | Default when `enroll` is absent | Where the dormancy is enforced | Mechanism |
|---|---|---|---|
| Fleet job (`defaults.jobs`, e.g. `weekly-worker-restart`) | enrolled (`enroll` defaults to `True`) | compose-time listing **and** enrollment skip | The unit files ARE written; the job's basename is additionally added to a `DORMANT` manifest sidecar in the fleet's `runtime/fleet/timers/`. The next Git update removes an installed job that is dormant now, and enrolls one that the fleet turned on ([how](fleet-update-lifecycle.md#a-teams-timed-job-turned-off-or-on)); `reconcile-fleet.sh`'s job-drift audit uses `unit_is_dormant()` (`lib-common.sh`) to avoid flagging it. A fleet opts a dormant job in with `defaults: { jobs: { <name>: { enroll: true } } }` in its own `fleet.yaml` — see [`fleet-yaml-schema.md`'s `fleet.defaults.jobs.<name>.enroll`](fleet-yaml-schema.md#fleetdefaultsjobsnameenroll). |
| Host service (`host.jobs`, `unit: service`, e.g. `plane-daemon`) | **dormant** unless `enroll` is exactly `true` | composition and Git publication | A dormant service emits no unit. An armed service is enrolled by the Git updater. Removing an existing native consumer is currently refused. |
| Host timer (`host.jobs`, e.g. `update-siblings`) | enrolled | composition and Git publication | `enroll: false` emits no unit. Host overrides belong in this host’s `system.yaml`, not `fleet.yaml`. The Git updater enrolls declared units and refuses removal of existing native consumers; there is no current `setup-system` walk-back. |

### History: `update-siblings`'s `enroll: false` used to do nothing

**[#1385](https://github.com/Claudfather/Claudlobby/issues/1385) — closed by
the defaults flip.** For most of this file's life the flag above had no code
effect at all. `compose_host_timers` read `enroll` only inside the
`cfg.get("unit") == "service"` branch, so a plain host timer's units were
written every `generate` regardless; and `host activate`'s `phase_host_jobs`
globbed `claudlobby-*.timer` / `claudlobby-*.plist` and enrolled **every file
it found**, never calling `unit_is_dormant()` — which had exactly two callers,
both fleet-scoped — because `compose_host_timers` wrote no host manifest for
it to check. So a plain `host activate` run enrolled `update-siblings`, the
one host job that **mutates operator source**, on every host, with a comment
beside it claiming the opposite.

It was survivable while nearly everything here shipped dormant. Under a rule
that ships doors **on**, "stays opt-in" becomes the only thing standing
between a root pull and the four categories, so the gap had to close with the
flip rather than after it.

The flip closed it with the fleet-job mechanism — compose the unit, list it in
a `DORMANT` manifest, teach `setup-system` to skip it. The **fold** moved it
one rung lower, to the mechanism host *services* already used: an unarmed host
job composes no unit at all. Two reasons. A manifest is a second mechanism to
keep in step with the first, and this one existed for a single job. And
dormancy that only applies *forward* is not dormancy: every host that had
already run the installer kept `claudlobby-update-siblings` **enabled and
firing weekly** while every new surface called it off — so the historical `setup-system` implementation
also walked back any installed `claudlobby-*` unit the current compose no
longer emits, refusing on an empty compose so a torn `generate` cannot tear
down a healthy host.

The old comment also printed the wrong recipe — `defaults: { jobs: {
update-siblings: { enroll: true } } }` in `fleet.yaml`, which is the
**fleet-job** mechanism and could never have reached a host job.
`load_host_jobs()` reads only `system.yaml`'s `host:` section, independent of
any `FleetConfig`; its docstring says host jobs "deliberately bypass the fleet
defaults merge." Arm a host job in **that host's own `system.yaml`**.

## `defaults.hooks`

Same entry shape as `fleet.yaml`'s `bots.<name>.hooks` / `defaults.hooks` —
see [`fleet-yaml-schema.md`'s `bots.<name>.hooks`](fleet-yaml-schema.md#botsnamehooks)
for the field table (`command`, `matcher`, `type`, `timeout`, `async`); this
file doesn't add or change any of them, it just supplies the platform-wide
base layer. Merge is `_merge_hooks_dedup` (`config.py`) at every layer —
system, then fleet `defaults.hooks`, then bot-level — identity is
`(command, matcher)`, later layers win a collision, order is otherwise
preserved. Currently ships:

| Event | Command | Notes |
|---|---|---|
| `PreToolUse` | `claudlobby/_runtime_scripts/bot-vitals.sh` | always active |
| `PreToolUse` | `claudlobby/_runtime_scripts/gh-mention-guard.sh` | always active, for the GitHub server's tools (`mcp__.*github.*__.*`) — rewrites `@handle` out of their text (#1019); a bot's `tools/gh` wrapper does the same for `gh` |
| `PreToolUse` (`Bash`) | `claudlobby/_runtime_scripts/vault-git-guard.sh` | refuses listed git commands that move HEAD or refs (checkout, rebase, reset, merge, a pull without `--ff-only` and others) inside the bot's vault |
| `PreToolUse` (`Bash`) | `claudlobby/_runtime_scripts/credential-echo-guard.sh` | refuses some command forms that would print a credential held in the environment |
| `PreToolUse` (`Bash`) | `claudlobby/_runtime_scripts/signal-guard.sh` | refuses `pkill` and `killall`, and some `kill` forms, such as one whose pid comes from a process lookup |
| `PostToolUse` | `claudlobby/_runtime_scripts/bot-vitals.sh` | always active |
| `PostToolUse` (Telegram reply) | `claudlobby/_runtime_scripts/plane-telegram-out.sh` | records the reply |
| `UserPromptSubmit` | `claudlobby/_runtime_scripts/plane-telegram-in.sh`, `plane-dispatch-in.sh`, `turn-marker.sh` | records what arrived and when |
| `Stop` | `claudlobby/_runtime_scripts/plane-rc-relay-out.sh`, `usage-limit-hook.sh`, `turn-marker.sh` | records a relayed answer and the turn's end; clears an earlier usage-limit or signed-out record once newer input has arrived |
| `StopFailure` | `claudlobby/_runtime_scripts/usage-limit-hook.sh`, `turn-marker.sh` | records a usage-limit stop, a refused Claude sign-in or another error by its name, and the turn's end |

A fleet disables the whole category, the three guard hooks included, with `system_defaults: { hooks: false }`
in its own `fleet.yaml`, or overrides/extends individual events by declaring
`defaults.hooks` itself (its version wins the dedup).

## `defaults.observability`

Three of the fields (`pulse_interval`, `activity_stuck_threshold`, `dispatch_deadline`) of `fleet.yaml`'s `bots.<name>.observability` — see
[`fleet-yaml-schema.md`'s `bots.<name>.observability`](fleet-yaml-schema.md#botsnameobservability)
for the emitted env vars and per-field validation. This file supplies the
platform floor; a fleet's own `defaults.observability` (or a bot's own
`observability:`) overrides per-field via a shallow merge — declaring one
field doesn't reset the others. Current floor values: `pulse_interval: 300`,
`activity_stuck_threshold: 1800`, `dispatch_deadline: 86400` (seconds; `0` =
open-ended).

**`dispatch_deadline` is the default deadline for routed work.** `task assign`
and `task reassign` without `--expected-by` freeze now plus the fleet manager's
resolved value, once per request, so a retry keeps that deadline. `0`, or an
explicit `--expected-by none`, means open-ended. See
[`fleet-yaml-schema.md`'s `bots.<name>.observability`](fleet-yaml-schema.md#botsnameobservability).
The note beside the number in `claudlobby/system.yaml` says the same, and asks
that the default not be lowered merely to quiet false alerts across every fleet.
If no tier sets the field, including when a fleet turns this tier off with
`system_defaults: { observability: false }`, the default is still 86400.

## `defaults.jobs`

Same entry shape as `host.jobs.<name>` (see [Job entry fields](#job-entry-fields)
above), minus `unit: service`. These compose into **fleet-level** systemd/launchd
units — one set per fleet, not one per host. Current roster:

| Job | Schedule | `enroll` |
|---|---|---|
| `fleet-pulse` | `interval_from: observability.pulse_interval` | *(absent — enrolled)* |
| `keepalive` | `interval: 60` | *(absent — enrolled)* |
| `log-rotation` | `interval: 86400` | *(absent — enrolled)* |
| `creds-check` | `interval: 3600` (hourly; the private CLI `_creds-check-tick`) | *(absent — enrolled)* |
| `reload-fleet` | `*-*-* 03:30:00`, one minute later for each fleet before this one on the host (`slot: true`) | *(absent — enrolled)* |
| `connector-copies` | `*-*-* 03:45:00`, one minute later for each fleet before this one (`slot: true`; the private CLI `_connector-copies-tick`, which is `host cache warm`) | *(absent — enrolled)* |
| `weekly-worker-restart` | `Sun *-*-* 05:00:00` | `false` (enforced — see [Dormancy](#dormancy-enroll-semantics-differ-by-scope)) |
| `data-sweep` | `Sat *-*-* 07:00:00` (script carries `--purge`) | *(absent — enrolled)* |
| `task-recheck` | `interval: 21600` (6h) | *(absent — enrolled);* the private timer entrypoint skips on `TASK_RECHECK_ENABLED=0` |
| `manager-checkin` | `interval: 900` (15 min) | `false` (dormant — injects `/checkin` into an idle, equipped manager) |
| `session-export` | `interval: 900` | enrolled by default; private tick skips loudly on `SESSION_EXPORT_ENABLED=0` |

`task-recheck` is enrolled by default. Its generated unit invokes the selected
CLI's private tick entrypoint with an explicit fleet, which mints a fresh request
UUID and calls the same canonical operation as public `task recheck`. The
entrypoint no-ops loudly when `TASK_RECHECK_ENABLED=0`; composition carries that
resolved tier value onto the unit (`FLEET_JOB_ARMING`), since timers do not
source `.env` themselves.

Merge (`_merge_system_into_defaults`'s `jobs` branch, `config.py`) is
**by job name**, with **field-level shallow spread within a job**: a fleet's
`defaults.jobs.weekly-worker-restart: { enroll: true }` overlays just that
one field onto the system entry rather than replacing the whole job — the
fleet doesn't have to repeat `script`/`schedule`/`type` to opt in. Sibling
jobs the fleet doesn't mention are carried through untouched. The whole
category is gated on `fleet.system_defaults.timers` (and `.enabled`) — see
[`fleet-yaml-schema.md`'s `fleet.system_defaults`](fleet-yaml-schema.md#fleetsystem_defaults)
for the opt-out shape, and its
[`fleet.defaults.jobs.<name>.enroll`](fleet-yaml-schema.md#fleetdefaultsjobsnameenroll)
section for the per-job opt-in recipe — both documented from the fleet.yaml
side already; this doc is the system.yaml side of the same merge.

### A failed fleet job raises an alert

Every service the composer generates for a fleet job (each `defaults.jobs`
entry, the `fleet.sweep` unit and each briefing slot) names its fleet's failure
template under `[Unit]` (#2522):

```ini
OnFailure=<service_prefix>.job-failed@%n.service
```

The template, `<service_prefix>.job-failed@.service`, is composed beside the job
units. The Git update publishes it with them, and parks and restores it like
any other generated unit, but never enables, starts or pauses it. When a job's
service fails (a non-zero exit, a crash or a timeout), systemd starts one
instance of the template named for that service, and the instance runs the
installation's CLI:

```bash
claudlobby --root <data root> --fleet <fleet> fleet notify --level alert --event job_failed \
  --message "<unit> failed: journalctl --user -u <unit>"
```

- **What it records:** one `fleet_alert` event on the fleet's plane for each
  failure (source `fleet-notify`), with `job_failed` and the message in its
  data. The type is `fleet_alert`, not `job_failed`: find these with
  `claudlobby --json --fleet <fleet> event list --type fleet_alert`, or with
  `--critical`. `--type job_failed` finds nothing.
- **Whom it reaches:** the fleet manager's pane and the fleet's alert chat:
  the target fleet-pulse escalates to (the `fleet_pulse` block in
  [`fleet-yaml-schema.md`](fleet-yaml-schema.md)), or, in a fleet that
  declares no pair, the manager's own chat, posted by the manager's own bot
  (#2654). Each channel pages once for
  a unit, and again after `renotify_after_s` (6 h by default) while the unit
  keeps failing; every failure is still recorded.
- **What stays out:** bot services (fleet-pulse watches them), host jobs, which
  have no fleet to notify, and launchd, which has no `OnFailure=`: the plists
  carry nothing. fleet-pulse reports those instead: once a sweep it lists the
  owned units that are failed (`claudlobby host supervision failed`), records
  each episode once as `unit_failed`, and pages a fleet's own unit through
  the fleet's escalation chat; a host unit pages nobody until a host recipient
  is declared (#1611). The template has no `OnFailure=` of its own: an
  instance whose alert failed stays failed, and fleet-pulse reports it too.
  Its journal is `journalctl --user -u '<service_prefix>.job-failed@*'`.

To see one alert without failing a job, start an instance by hand:
`systemctl --user start <service_prefix>.job-failed@test.service` raises one
alert that names `test`.

#### Attaching the template to your own unit

A unit of your own can raise the same alert. Give it a drop-in:

```ini
# ~/.config/systemd/user/<your-unit>.service.d/20-on-failure.conf
[Unit]
OnFailure=<service_prefix>.job-failed@%n.service
```

Then run `systemctl --user daemon-reload`, and check it with
`systemctl --user show -p OnFailure <your-unit>.service`. Its failures alert
that fleet. The native inventory owns the instance systemd loads for your
unit, as an instance of a declared template, so it does not block
the update; your unit and its drop-in stay yours. Do not install a
template of your own that runs the CLI from under the data root: the inventory
reads such a file as a Claudlobby unit that nothing declares.

## `fleet.system_defaults` — what it gates, from this side

`fleet.yaml`'s `system_defaults:` field (full shape documented in
[`fleet-yaml-schema.md`](fleet-yaml-schema.md#fleetsystem_defaults)) reads eight
booleans off `SystemDefaultsConfig`. Only three of them gate content that
actually lives in *this* file:

| `system_defaults` key | Gates | Declared in `system.yaml`? |
|---|---|---|
| `enabled` | master switch — `false` disables every category below | n/a |
| `hooks` | `defaults.hooks` | yes |
| `observability` | `defaults.observability` | yes |
| `timers` | `defaults.jobs` | yes |
| `guardrails` | `DEFAULT_GUARDRAILS` — currently `claudlobby-dev-in-projects`, `no-push-main`, `no-destructive-git`, `pii-protection`, `no-fabrication`, `confirm-before-send` | **no** |
| `protocols` | the INSTRUCT-tier protocol defaults — currently `context-management`, `telegram-routing` and `telegram-formatting` (the last two for a bot with a Telegram channel), and the `shared-documentation` / `shared-documentation-vault` pair | **no** |
| `resources` | `DEFAULT_RESOURCES` — currently `timezone` | **no** |
| `skills` | the default skills — currently `status`, on the fleet manager | **no** |

The last four don't correspond to a `guardrails:`/`protocols:`/`resources:` key in this
file — there isn't one, at either the `host:` or `defaults:` level — because
they don't gate *content declared here*. They gate a separate,
compositor-internal default registry, `claudlobby/defaults.py`'s
`REGISTRY`, which is Python code (with its own tier system — RESTRICT / INSTRUCT
/ WIRE — and its own admission bar per tier), not YAML. If you're looking for
where a new estate-wide default guardrail, protocol or resource gets declared, it's
that registry, not this file.

## Composition & enrollment

Output locations:

- **Host jobs** compose to the installation's host-unit set, one per
  host. **Fleet jobs** compose with their selected fleet. The Git update
  (`claudlobby host update apply`) records both, enrolls declared units and turns off a fleet job that `fleet.yaml`
  turned off (removing a host job or service is currently refused)
  through the native owner; it is effectful, not a preview ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)).
  `config diff` compares published output with current disk state; it does not
  preview edited authored source, and `config diff FINGERPRINT` reads a
  retained pending render. A first fleet is prepared with
  `fleet setup --plan-only` and ordinary `fleet setup` dispatches
  ([Getting started](getting-started.md)). Neither a standalone
  compose-only host command nor a checkout installer is part of this path.

## Changing a running fleet or host

- **A `host:` override** is host-wide. Apply the reviewed change with
  `claudlobby host update apply`; the update owns both composition and native
  enrollment. See [Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery); after an interruption use `host update status` and
  `host update continue`.
- **A `defaults:` edit** (hooks/observability/jobs) follows the same Git update
  path, which applies the composed artifacts and owns native enrollment. See
  [`fleet-update-lifecycle.md`](fleet-update-lifecycle.md) for when a running
  bot observes each carrier.

## Two dormancy patterns: composed vs. enrolled

This file participates in two structurally different dormancy mechanisms
used throughout the codebase, and it's worth keeping them distinct:

1. **Env-var self-gate inside an always-composed artifact.** A script is
   composed onto *every* bot or unit unconditionally (cheap, harmless on its
   own) and consults an env var at runtime. Since the defaults flip most of
   these are **opt-outs** — `TASK_RECHECK_ENABLED`, `PLANE_EXPIRE_ENABLED`,
   `PLANE_PRUNE_ENABLED`, `SPINDOWN_RECEIPT_ENABLED` all run unless a tier
   says exactly `0`, and say so loudly when it does. No opt-in self-gate
   remains among the composed hooks. clauDNA's model-spending `CLAUDNA_*` gates
   are composed from `bots.<name>.claudna`. `PLANE_EMIT_ENABLED`
   reaches only the registry scan: a `0` refuses a new team or bot before
   anything starts, and turns off the scan at the end of an update for a team
   that is there already;
   `PLANE_EMIT_DISABLED=1` is the one silencer for every runtime door.
   Remember the carrier split: a **timer** unit sources no `.env`, so the
   composer stamps the tier's resolved value as an `Environment=` line — which
   under an on-by-default rule matters most for the `0`, since an off switch
   that cannot reach the door is not an off switch.
2. **`enroll:` gates whether the scheduling artifact exists or gets enrolled
   at all** — a property of the job/service entry itself, not runtime
   behavior inside an always-present script. This is the mechanism the
   [Dormancy](#dormancy-enroll-semantics-differ-by-scope) table above covers,
   and — as that section documents — it is enforced differently for a fleet
   job, a host service, and a host timer. Don't assume an `enroll: false`
   you see in `system.yaml` behaves like the other two just because the key
   name is the same.

## Validation & visibility

- `claudlobby config validate` checks the merged fleet configuration, including
  fleet job script paths, startup delay ranges, manager-checkin eligibility and
  alert configuration. The checks are not a full validation of `system.yaml` or
  of host-job behavior. `_validate_timers` follows the fleet's system-default
  and timer gates.
- `claudlobby host doctor --switches` shows the resolved switch table, including
  host jobs and their enrollment policy. It is not proof that a native unit is
  healthy or that a scheduled job ran. The host-override loader separately
  rejects malformed job fields and non-boolean `enroll`; unknown job names are
  warned and ignored.
- Unfiltered `claudlobby config diff` compares the committed owned generated
  outputs with disk; it does not regenerate a preview of edited source or verify
  native service health. `config diff FINGERPRINT` reads the retained Git render
  for that fingerprint. See [Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)
  for review and update status.

## History

The file used to be `claudlobby/system_defaults.yaml`, and what is now
`defaults.jobs` used to be a bare top-level `fleet_timers:` key — the
enclosing `defaults:` wrapper didn't exist yet either; the original schema
was just `hooks:` / `observability:` / `fleet_timers:` at the top level, no
`host:` tier at all. `_resolve_system_yaml` in `config.py` raises loudly if a
stale `system_defaults.yaml` is found with no `system.yaml` beside it, rather than
silently ignoring it. The `host:` tier, the `defaults:` wrapper, and the
compose-time-dormant `unit: service` shape were all added later, as one
restructuring; the original design predates all three. Full narrative, decision forks, and a
line-by-line "shipped vs. never shipped" re-audit dated 2026-08-28:
[`plans/2026-06-09-system-defaults-tier.md`](plans/2026-06-09-system-defaults-tier.md).

## See also

- [`fleet-yaml-schema.md`](fleet-yaml-schema.md) — the second config tier
  (WHO the bots are), including `fleet.system_defaults` (the opt-out gate)
  and `fleet.defaults.jobs.<name>.enroll` (the fleet-side opt-in recipe this
  doc's `defaults.jobs` section points back to).
- [`projects-yaml-schema.md`](projects-yaml-schema.md) — the third config
  tier (WHAT the work is).
- [`fleet-update-lifecycle.md`](fleet-update-lifecycle.md) — carrier-by-carrier
  rules for whether and when a composed change reaches an already-running bot.
- [`environment-variables.md`](environment-variables.md) — the env vars this
  file's `defaults.observability` and dormant hooks emit/consume.
- [`plans/2026-06-09-system-defaults-tier.md`](plans/2026-06-09-system-defaults-tier.md)
  — design history, decision forks, and the current ship-status audit.

