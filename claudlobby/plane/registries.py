"""Package-owned registries (design §9b census + §11 field policy).

Phase 1 ships FIELD_POLICY (the classification registry — the ENFORCEMENT
source of truth: contracts read caps from here, the capture door reads
CONTENT membership from here; editing a cap HERE changes behavior).
SYSTEM_EVENT_SEVERITY (the system-event vocabulary, each type with its
severity) and METRIC_NAMES joined in Phase 2b.
"""

from __future__ import annotations

#: Who the reporter was TO THE PR they are citing (#1666). A CLOSED vocabulary
#: rather than free text, and the closure is the point: the consumer of this
#: field decides whether a bot may merge, so an unrecognised value must be a
#: refusal at the door rather than a string nobody can classify later.
#:
#: **There is deliberately no "unknown" member.** Absent (None) IS the third
#: state, and it has to stay distinguishable from `reviewed`: 19% of in-epoch
#: PRs have no citing report at all, and rung 1 must REFUSE for those rather
#: than read "no role recorded" as "not an author" and pass. A member spelled
#: `unknown` would invite a writer to record one, which converts an absence the
#: consumer can refuse on into a value it might accept.
PR_ROLES = ("authored", "reviewed")

# (family, field) -> {class: CONTENT|SENSITIVE|DIAGNOSTIC|METADATA,
#                     cap: bytes, proof: keep sha/bytes triple on drop}
FIELD_POLICY: dict[tuple[str, str], dict] = {
    ("communication", "body"): {"class": "CONTENT", "cap": 16_384, "proof": True},
    ("communication", "recipient_raw"): {"class": "SENSITIVE"},
    ("work_item", "body"): {"class": "CONTENT", "cap": 16_384},
    ("task", "summary"): {"class": "CONTENT", "cap": 4_096},
    # chunk M-A (#1481) — the task loop's authored text: why a task was
    # withdrawn or nudged, and what an escalation asks. Same class and cap as
    # `summary`; a metadata-mode capture strips all three together.
    ("task", "reason"): {"class": "CONTENT", "cap": 4_096},
    ("task", "question"): {"class": "CONTENT", "cap": 4_096},
    # What a question offers to choose from (`task escalate --choice`): two to four choices, each a name and a line,
    # as compact JSON. Authored text like the question beside it, so the same class and cap. Text and not a list,
    # because the capture door drops and refuses text only: a team that keeps no words then keeps no choices either.
    ("task", "choices"): {"class": "CONTENT", "cap": 4_096},
    # `by` is METADATA, deliberately: the card must still name WHO acted after
    # a metadata-mode capture strips the prose beside it ("needs you" with no
    # asker is a question nobody can route). But it is AUTHORED INPUT all the
    # same -- `--as <who>` and a bot name -- so it is capped like everything a
    # human types (the M-A fold, F11): unregistered, it was the one authored
    # field in the family with no cap at all, and a 4 KB "name" would ride into
    # every attention card. Small, because it is a NAME: the doors already
    # clamp an alias to 64 characters.
    ("task", "by"): {"class": "METADATA", "cap": 128},
    # `pr_role` is METADATA for the same reason as `by`, and registered
    # EXPLICITLY rather than left out (#1666): an unregistered field is not in
    # CONTENT_FIELDS and so survives a metadata capture by ACCIDENT. This one
    # must survive by RULE, because the failure is silent and passes -- a
    # stripped role reads as "no role recorded", which a merge gate reads as
    # "not the author". Stating the class here is what makes a future edit that
    # reclassified it a visible change rather than an omission.
    #
    # No cap, deliberately: it is a closed Literal (contracts.PR_ROLES), not
    # authored text, so the contract bounds it and a cap would never fire.
    # SENSITIVE entries below already carry no cap, so the shape is precedented.
    ("task", "pr_role"): {"class": "METADATA"},
    # Same class and the same reason as pr_role (#1710): provenance, not prose.
    # A metadata capture that stripped it would collapse "auto-resolved" into
    # "absent", and absent is a distinct third state meaning the writer predates
    # the field. Closed Literal, so no cap -- the contract bounds it.
    ("task", "link_source"): {"class": "METADATA"},
    # Same class, same reason again (#1711 B): a stripped withholding marker
    # reads as "nothing was withheld", which a consumer reads as "no attribution
    # was ever declared" -- the precise false clear the field exists to prevent,
    # re-entering through its own remedy. Closed Literal, so no cap.
    ("task", "pr_attribution_withheld"): {"class": "METADATA"},
    # `workstream_id` is METADATA for the same reason as `pr_role`, and
    # registered EXPLICITLY rather than left out (#1053): unregistered, it
    # would survive a metadata capture by ACCIDENT. It must survive by RULE,
    # because the failure is silent and passes -- a stripped workstream reads
    # as "in no workstream", which a reader grouping work by workstream takes
    # for a task never filed into one. No cap, like `pr_role`: the door reads
    # it from the task's own record, never from anything a caller types.
    ("task", "workstream_id"): {"class": "METADATA"},
    # Same class, same reason: without it a question stops waiting at the task's next event. No cap: it is `true`.
    ("task", "stays"): {"class": "METADATA"},
    ("workstream_event", "note"): {"class": "CONTENT", "cap": 4_096},
    ("workstream_event", "waiting_on"): {"class": "METADATA"},
    ("workstream_event", "next_step"): {"class": "CONTENT", "cap": 4_096},
    ("transmission", "destination"): {"class": "SENSITIVE"},   # rides detail
    ("system", "data"): {"class": "DIAGNOSTIC", "cap": 16_384},
}

CONTENT_FIELDS: dict[str, tuple[str, ...]] = {}
for (_family, _field), _pol in FIELD_POLICY.items():
    if _pol["class"] == "CONTENT":
        CONTENT_FIELDS[_family] = CONTENT_FIELDS.get(_family, ()) + (_field,)


def cap_for(family: str, field: str) -> int:
    return FIELD_POLICY[(family, field)]["cap"]


# kind=system severity is REGISTRY-OWNED (§9b: "ingest stamps it from the
# package-owned seed module; callers cannot set it; unknown type => null").
# A caller-supplied severity is a caller bug (ContractViolation via the strict
# wire model).
#
# This dict is the fleet's one event-type vocabulary: every type the runtime,
# the library and the package record is a key (a harness records only into its
# own throwaway plane). An unknown token still INGESTS (F19), but with NULL
# severity, so no critical read can show it, and registering it later does not
# re-stamp the rows already stored. tests/test_event_type_registry.py fails on
# a writer whose type is missing here, and on a document whose own list
# disagrees with this one; tests/test_service_is_crash_looping.py fails on a
# fleet-pulse list that names a type not critical here.
#
# critical is what `event list --critical` and a bot's brief select, and what
# fleet-pulse's two reads choose their types from; notice is the record. The
# rule for a new type: raised through emit_failure_alert (a FLEET ALERT),
# critical; through emit_fleet_notice or notify_currency (a FLEET NOTICE),
# notice; recorded directly by a writer, notice unless it is a fault that writer
# pages someone to fix.
SYSTEM_EVENT_SEVERITY: dict[str, str] = {
    "fleet_alert": "critical",
    "fleet_notice": "notice",
    "daemon_started": "notice",
    "daemon_stopping": "notice",
    "spool_drain_completed": "notice",
    # cutover chunk 3 — the shadow primitive's record (J4). The shadow is
    # gone (F18 R2a); the names stay REGISTERED so the rows it recorded
    # still classify.
    "shadow_parity_clean": "notice",
    "shadow_parity_diverged": "critical",
    # cutover chunks 5 / 6b — the epochs the transition recorded (a reader
    # declared, the legacy writes retired). The machinery is gone (F18 R3:
    # the plane is the only source); the names stay REGISTERED so the rows
    # the estate recorded still classify.
    "cutover_declared": "notice",
    "legacy_write_retired": "notice",
    # cutover chunk 7a — a report whose status reached no task event (a terminal
    # note that resolved nothing): the status the idle-worker check reads.
    "report_status": "notice",
    # The faults the runtime records about a bot or its fleet: a session or
    # unit gone, a pane that stopped working, a failed script, an overdue
    # dispatch, a bridge down, a reload or restart that failed, a start that
    # never settled.
    "session_missing": "critical",
    "service_down": "critical",
    "activity_stuck": "critical",
    "script_error": "critical",
    "overdue_dispatch": "critical",
    "bridge_down": "critical",
    "reload_failed": "critical",
    # #3090: a required-plugin update that failed at a bot start, raised
    # through emit_failure_alert once for the start, after the bot is up. A
    # failed update in the daily reload is reload_failed.
    "plugin_update_failed": "critical",
    # #3399: a daily connector download still at one package a day later.
    "connector_copies_stuck": "critical",
    "restart_failed": "critical",
    "rc_timeout": "critical",
    # #2423: Claude Code skipped the bot's Telegram channel at connect (the
    # channel decision in the plugin's MCP log): the poller runs and replies go
    # out, and no inbound message reaches the session. Raised through
    # emit_failure_alert by bring-up and keepalive.
    "channel_refused": "critical",
    # #2713: a bot start whose native launch refused to continue the retained
    # conversation, so the bot stays down while its service manager retries.
    # Raised through emit_failure_alert by start-bot.sh once per reason
    # (data/.launch-refused), naming the way out: `bot start BOT --fresh`.
    "native_launch_refused": "critical",
    # A bot start that could not read the bot's screen, so it did not type its prompts and went on.
    # Raised through emit_failure_alert by start-bot.sh once for the start (start_unread_alert),
    # naming the prompts. Nothing sends them again: the remedy is a person looking at the pane.
    "start_pane_unreadable": "critical",
    # Two starts of a bot in a row that were cut off before it was ready. Raised through
    # emit_failure_alert by start-bot.sh once until a start gets that far (data/.start-cut-off),
    # and not while systemd retries a failed start: crash_loop names that.
    "start_cut_off": "critical",
    # #1769: a unit failing its start over and over, which the per-phase boot
    # gate had been reading as "boot in flight" forever. Critical so the
    # escalation read (severity = 'critical') can page it.
    "crash_loop": "critical",
    # #2243: a declared bot with no unit file and no stop record, a unit lost with
    # nobody having stopped it (a botched disenroll, a broken activation, a deleted
    # unit directory). Critical so the escalation counts it: one cause, in place of
    # the service_down and session_missing such a bot raised before.
    "unit_missing": "critical",
    # #2070: a bot whose input box holds text that was never submitted, with no
    # turn running (keepalive's HELD verdict), paged in place of activity_stuck.
    # Critical like the page it replaces; the remedy is an operator Enter, not
    # a restart, so it is not one of fleet-pulse's Telegram escalation types.
    "input_held": "critical",
    # #996: a bot a claude.ai usage limit still holds after the limit's printed
    # reset (keepalive's LIMIT verdict, past its resume window), paged in place
    # of activity_stuck. Critical like input_held, and like it not one of
    # fleet-pulse's Telegram escalation types: the remedy is a prompt to the bot.
    "usage_limit_held": "critical",
    # #997: a bot whose pane keepalive cannot read (its UNKNOWN verdict: no
    # running turn, no prompt, no held box and no usage limit) past the
    # threshold, with no tool call since. After an IDLE tick such a pane keeps
    # data/.idle, so activity_stuck never fires for it. Critical like
    # activity_stuck, and not one of fleet-pulse's Telegram escalation types:
    # the remedy is a person looking at the pane.
    "pane_unknown": "critical",
    # #2532: an owned host or fleet unit in the failed state (systemd
    # ActiveState=failed, or a launchd job not running after a non-zero exit),
    # recorded by fleet-pulse once an episode: data.unit, scope, surface,
    # detail, and template for a failure template's instance. Critical like the
    # fleet_alert a failure template records. Not one of fleet-pulse's
    # escalation types: the pulse pages a fleet's own unit itself, once an
    # episode, and a host unit pages nobody until #1611 names a recipient.
    "unit_failed": "critical",
    # #996: the bot's own StopFailure hook recording a usage-limit stop (the
    # limit line in data.limit_line), and keepalive's one resume for a reset
    # (data.menu, data.outcome).
    "usage_limit_hit": "notice",
    "keepalive_limit_resume": "notice",
    # #3126: the same hook recording a turn that ended on any other error but a refused
    # sign-in (data.error, Claude Code's own name for it). The record alone: fleet-pulse
    # tells the manager while the bot sits idle after it (_check_failed_turn).
    "turn_failed": "notice",
    # A turn a restart cut off, or one Claude refused for its sign-in (start-bot.sh
    # found data/.turn-open or data/.signed-out at a resumed start), or background work a restart
    # ended (data/.turn-tasks): keepalive's one recovery prompt once the bot is idle, submitted
    # (work_resume_prompt, the record the fleet digest times the next report
    # from), or not sent (work_resume_failed, raised through emit_failure_alert,
    # anchored on the fleet like every FLEET ALERT, and never retried).
    "work_resume_prompt": "notice",
    "work_resume_failed": "critical",
    # A new Claude sign-in is saved for a bot Claude refused, and keepalive's one
    # restart for it failed (emit_failure_alert, anchored the same way, never retried).
    "signin_restart_failed": "critical",
    # #2243: the stop door's audit rows, who stopped or started a bot and why
    # (data.by, data.reason). fleet-pulse reads the stop door's local record, never these.
    "bot_stopped": "notice",
    "bot_started": "notice",
    # #1583: the restart door's row: who asked, why, for which session, and whether it came up.
    "bot_restarted": "notice",
    # #2065: who paused or resumed a fleet, and why. The check-in beat holds on the
    # local pause record; `fleet_resumed` counts as a change for its quiet gate.
    "fleet_paused": "notice",
    "fleet_resumed": "notice",
    # #4075: who asked that nothing restarts or stops a bot for some hours, and who took that
    # note away. A note that runs out, or ends with a new session, records nothing.
    "bot_left_alone": "notice",
    "bot_leave_alone_ended": "notice",
    # #1924: historical launchd reenrollment deferral, retained for old facts.
    "job_reenroll_deferred": "notice",
    "alert_delivery_failed": "notice",
    "dispatch_orphaned": "notice",
    # fleet-pulse pushes it to the manager, but as routing, not a fault.
    "worker_unassigned": "notice",
    "pane_stuck": "notice",
    # #3229: a turn that waits on a command the bot started, past the threshold of
    # activity_stuck and under its hour; one row for each wait, no push.
    "activity_waiting": "notice",
    "wip_uncommitted": "notice",
    # #2332: a browser outside a render scope, pushed to the manager once; a report,
    # never a fault the pulse can fix, and the pulse never stops it.
    "browser_outside_render": "notice",
    "send_miss": "notice",
    "send_retry": "notice",
    "send_blind": "notice",
    "send_blind_recovered": "notice",
    # #1236: a send that was not submitted. The box never showed the typed
    # payload (payload-not-shown) or could not be read (recipient-unreadable), so
    # the Enter was withheld, or it still showed the payload after the last Enter
    # (payload-still-in-box). The text is in the box, or
    # may still land there, unsubmitted.
    "send_unsubmitted": "notice",
    # #2105: a CLI delivery the receiver had not submitted after the receipt wait,
    # whose box held exactly that message in an idle pane, got one or two Enters
    # from the messaging operation owner. data.match says whether the box showed
    # the message's text or only a paste chip.
    "delivery_enter_repaired": "notice",
    # #2036: a pane send that went out WITHOUT the recipient's send lock,
    # because no lock could be taken at all (a refused one is send_miss).
    "send_unlocked": "notice",
    "resume_skipped": "notice",
    "plugin_marketplace_failed": "notice",
    # #2158: a bot session start on Linux that did not run under its own child
    # subreaper, so the session's orphans (if it started) re-parent to the user
    # manager; data.report says why, or why the start failed.
    "bot_subreaper_unavailable": "notice",
    # #2184: the pulse found a live session's tmux server whose parent is not
    # a bot-subreaper (it died mid-session, or never took its name);
    # data.parent names what the server's parent is now.
    "bot_subreaper_missing": "notice",
    "briefing_deferred": "notice",
    "briefing_dispatched": "notice",
    "briefing_failed": "notice",
    # #1826: a slot that was missed, sent once as a FLEET NOTICE. notice -- the
    # notice path's own manager push and Telegram line are the page.
    "briefing_missed": "notice",
    # #3405: a post a bot makes on GitHub with gh. github_post is recorded before
    # it is sent (its hidden ID, kind, repository and the bot's open tasks, never
    # its text), github_post_sent holds its link, and the reason when it went out
    # unsigned. Neither is on retention's prune list: they say who wrote what for
    # as long as the Plane lives.
    "github_post": "notice",
    "github_post_sent": "notice",
    # manager check-in (spec section 5): the beat fired, or it did not and why.
    # Ratelimit and unreachable are deliberately NOT rows -- the first is
    # derivable from checkin_triggered, the second cannot reach the plane.
    "checkin_triggered": "notice",
    "checkin_skipped": "notice",
    "audit_selected": "notice",
    "audit_dispatched": "notice",
    "audit_deferred": "notice",
    "audit_failed": "notice",
    "sweep_repo_unreachable": "notice",
    "bot_teardown_started": "notice",
    "handoff_skipped": "notice",
    "fleet_rescue": "notice",
    # cutover B2 — the keepalive tick's transitions and the vitals hook, through
    # the fleet-event door (the per-tick verdicts ride the heartbeat sample)
    "keepalive_restart": "notice",
    # start-bot.sh, once per session it starts: `cause` (watchdog, operator,
    # self, rolling, weekly, update, retry, boot or unattributed) and
    # `conversation` (resume or fresh). Every start records one, so it is never
    # an alert.
    "bot_session_started": "notice",
    "bridge_heal": "notice",
    "keepalive_skip": "notice",
    "keepalive_reload": "notice",
    "tool_call": "notice",
    # chunk K (#1467): `claudlobby fleet reports ack` records the viewer's read
    # position as a plane fact — informational, never an alert
    "reports_acked": "notice",
    # #1503: the per-finished-session digest (transcript-digest.sh SessionEnd
    # hook), moved off the retired transcript-digest-<date>.jsonl onto the
    # plane. Informational — the monitor's substrate, never an alert.
    "session_digest": "notice",
    # #2145 F6: session-export records each sealed clauDNA segment. The old
    # session_digest entry above stays so historical rows classify.
    "session_summary": "notice",
    # Record only; the independent alert door pages and records fleet_alert.
    "export_stalled": "notice",
    # One Claude Code compaction, from its compact_boundary transcript row,
    # recorded once by the pulse (claudlobby.compactions, #2206).
    "compaction": "notice",
    # The prompt tokens of the first main-chain call after a compaction, beside
    # its post_tokens, recorded once by the pulse (claudlobby.compactions, #2206).
    "compaction_first_call": "notice",
    # #1053: a bot's request for its own compaction (`bot compact` on itself, or
    # its close of an assignment past the floor: data.by, data.request_id,
    # data.context) and its withdrawal (`--cancel`). A reader
    # acts on the request file, data/.compact-request, never on these rows.
    "compact_requested": "notice",
    "compact_cancelled": "notice",
    # #1053 build PR 4: keepalive's executor acting on that request. It typed
    # /compact (data: the request, the slot's lease, every guard's reading); a
    # compact_boundary row newer than the send proved it (with its sizes); or
    # none came within the lease's 10 minutes, critical, since a compaction
    # asked for and not done is a fault nothing resends: `event list --critical`
    # and the bot's own brief show it. A guard that said not now, or ended the
    # request unsent, writes
    # compaction_skipped with its reason, once per reason per request.
    "compaction_sent": "notice",
    "compaction_proven": "notice",
    "compaction_not_proven": "critical",
    "compaction_skipped": "notice",
    # #3779: the one line that a request made with --carry-on gets once it is
    # over: sent; skipped, since the bot did not need it; or failed,
    # critical, since nothing sends it again and the bot can stand idle with
    # open work.
    "compaction_carry_on_sent": "notice",
    "compaction_carry_on_skipped": "notice",
    "compaction_carry_on_failed": "critical",
    # manager check-in (spec §7): the decision record, and the join row a
    # `dispatch-task.sh --checkin` appends to its batch. notice — the record
    # IS the point; nothing here pages.
    "checkin_decision": "notice",
    "checkin_dispatch": "notice",
    # #1686: the host's heavy-job slot. A hold and its release, a call refused
    # because every slot was taken or a free one was another caller's turn, a
    # hold whose holder died without a release (across_reset: it was running
    # when the host reset, #1644's evidence), a heavy-looking command the
    # matcher would not parse, and (#2124) a queue ticket dropped because its
    # holder stayed silent once a slot was free, and (#2221) a render the
    # render profile killed (at a stop line, its time limit, a signal, or by
    # its keeper when the runner died) and a render hold lifted, with who
    # lifted it. The record, never a page.
    "heavy_slot_acquired": "notice",
    "heavy_slot_released": "notice",
    "heavy_slot_refused": "notice",
    "heavy_slot_unreleased": "notice",
    "heavy_slot_unparsed": "notice",
    "heavy_slot_ticket_dropped": "notice",
    "heavy_slot_stopped": "notice",
    "heavy_slot_hold_lifted": "notice",
    # The public-write guard: a refused GitHub-bound write (the record), and an
    # armed guard that found no host list. That one is critical because the
    # protection someone armed is off until the list is written: it shows in
    # `claudlobby event list --critical` and under ALERTS in the bot's brief. It
    # does not page (fleet-pulse pages a fixed list of types).
    "public_write_refused": "notice",
    "public_write_guard_unarmed": "critical",
    # #2090: the credential-echo guard. A Bash call refused because it would
    # print an env-held credential (the row and the CLI, never the command),
    # and a command its decider could not read (allowed, and counted). The
    # record, never a page.
    "credential_echo_refused": "notice",
    "credential_echo_unparsed": "notice",
    # #1069: the signal guard. A Bash call refused because it would signal a
    # process the caller did not start (the kinds of target, never the
    # command). The record, never a page.
    "signal_guard_refused": "notice",
    # #2697: a SessionStart the native-session capture refused to bind to the bot's
    # receipt (data.reason, data.label), until then only a line on the pane. A
    # headless session's hook is refused by design. The record, never a page.
    "native_capture_refused": "notice",
    # #3399, 1d: the connector launcher, at each start of a local MCP server.
    # A server not started because a key it cannot work without is empty is
    # critical: the bot runs without that service until someone sets the key,
    # so it shows in `claudlobby event list --critical` and the bot's brief. It
    # does not page. A server started with an empty key it may not need, and
    # one that fell back to npx, are the record. 1e: so is a dated uvx server
    # that started through uvx because its copy is missing or its Python gone.
    "connector_not_started": "critical",
    "connector_key_empty": "notice",
    "connector_npx_fallback": "notice",
    "connector_uvx_fallback": "notice",
    # FLEET ALERTs (emit_failure_alert): each records its caller's own type and
    # pages the manager and Telegram. Where each row lands is in the
    # fleet-observability protocol's table. From the host jobs: disk-monitor,
    # fleet-memory-check, plane-host-probe (swap thrash, once an episode, and a
    # thrash line file it refuses, once a bad edit), host-health-check (one of
    # three types, by finding), update-claude-code and vault-sync.
    "disk_high": "critical",
    "memory_high": "critical",
    "memory_thrash": "critical",
    "memory_thrash_unarmed": "critical",
    "undervoltage": "critical",
    "storage_stall": "critical",
    "host_health": "critical",
    "binary_update_failed": "critical",
    "binary_unrunnable": "critical",
    "vault_sync_failed": "critical",
    # ...and from the fleet jobs: a bot's keepalive that failed to run
    # (keepalive-all), the live bots no keepalive tick has watched past the
    # threshold (fleet-pulse, one alert an episode that names them, #2862), a
    # halted rolling restart, and the alert target checks of fleet-pulse and
    # the key check (key_problems).
    "keepalive_failed": "critical",
    "keepalive_silent": "critical",
    "rolling_restart_stalled": "critical",
    "alert_target_refused": "critical",
    "alert_pair_unreachable": "critical",
    # FLEET NOTICEs (emit_fleet_notice): the same channels, framed as routine.
    "orphan_browser_reaped": "notice",
    "binary_update_skipped": "notice",
    "binary_prune_skipped": "notice",
    "binary_repaired": "notice",
    "vault_sync_recovered": "notice",
    # notify_currency: the debounced source-currency notices of notify-behind
    # and update-siblings.
    "source_behind": "notice",
    "source_release_gap": "notice",
    "source_unknown": "notice",
    "sibling_update_blocked": "notice",
    "sibling_update_failed": "notice",
    "sibling_updated": "notice",
    # Records nobody is paged for: which manager a host-scoped signal reached
    # (lib-common), a failed App token mint (git-credential-github-app), each
    # declared bot at a host boot and the boot's summary (boot-capture), the
    # vault git-state guard's denials and the targets it could not read,
    # vault-sync's failed-sync row on the vault itself (its page is
    # vault_sync_failed), and the code-audit-sweep skill's completion, which
    # the agent records.
    "alert_recipient_resolved": "notice",
    "auth_mint_failed": "notice",
    "boot_capture": "notice",
    "boot_capture_summary": "notice",
    "vault_guard_denied": "notice",
    "vault_guard_unresolved": "notice",
    "vault_sync": "notice",
    "audit_completed": "notice",
    # The Python writers' records: a local operator's first contact
    # (operation_context), a task re-check and an empty one (task_recheck), an
    # empty workstream prune (workstream_operations), and a manager's move of a
    # task into another workstream (task_operations; every task read takes a
    # task's workstream from its newest move, so it must never join
    # retention's PRUNABLE_SYSTEM_EVENTS).
    "operator_first_seen": "notice",
    "task_recheck": "notice",
    "task_recheck_noop": "notice",
    "workstream_prune_noop": "notice",
    "task_moved": "notice",
    # `claudlobby project merge` moved a project's main to include one approved
    # commit (git_projects: data.project, task_id, permission_id, branch,
    # commit, before, after, commit_subject). `inventory` tells a project's
    # newest one, so it must never join retention's PRUNABLE_SYSTEM_EVENTS.
    "project_merged": "notice",
    # A bot start could not clone a declared project into projects/<name>
    # (lib-common's clone_project_copies: data.project, data.reason, one of
    # clone_failed, not_a_clone, origin_differs, not_a_shared_repository). The bot
    # starts without that copy; critical so its brief shows the missing copy.
    "project_clone_failed": "critical",
    # A run of the managed updater's job ended unfinished or refused, left a unit
    # unhealthy, or was killed (git_update: data.reason, request_id, phase,
    # attempt). Once a run: by the run itself or, for a killed one, by the next
    # `host update continue`. The updater posts its own Telegram alert.
    "host_update_stopped": "critical",
    # The key check (key_problems, #3400): a key at one level that a provider
    # refused, or that nothing gives a bot, opens a problem; reminders follow at
    # 1, 3 and 7 days and then weekly, and a works ends it. The newest of these
    # says whether it is open. A key that gets no answer is never a problem:
    # it says "not verified since" on the same days. Kept for good, since a
    # problem's age is read from them.
    "key_problem_opened": "critical",
    "key_problem_reminded": "critical",
    "key_problem_recovered": "notice",
    "key_unverified_reminded": "notice",
    # A key was saved or removed through claudlobby (connector_changes, #3401):
    # which key, at which level, what was done and through what, never the
    # value or anything about it. Kept for good, as the record of when each
    # key changed.
    "key_changed": "notice",
    # A person wrote down how much of the week's limit is used (usage_reading, #2461). An event of no team,
    # because all teams on the computer can use the same login. Kept for good.
    "usage_reading": "notice",
    # Each start of the computer, with how the boot before it ended (host_boot_record, #1644, #995). An event of
    # no team. Kept for good: one row a boot.
    "host_rebooted": "notice",
    # The operator holds new heavy runs, or lifts the hold (`host hold`, #2160). Events of no team, kept for good.
    "host_hold_set": "notice",
    "host_hold_lifted": "notice",
}

# Where the data of a type names bots besides the one its row is recorded for:
# `event list --bot` finds the row by those names too (#1585). A place with a
# dot is a record that holds the bot's fleet as well. An alert or a notice whose
# script passes names keeps them in `bots`, and tests/test_event_type_registry.py
# fails on one that is missing here.
SYSTEM_EVENT_NAMED_BOTS: dict[str, str] = {
    "bridge_down": "bots",
    "briefing_missed": "bots",
    "channel_refused": "bots",
    "keepalive_failed": "bots",
    "keepalive_silent": "bots",
    "native_launch_refused": "bots",
    "plugin_update_failed": "bots",
    "reload_failed": "bots",
    "restart_failed": "bots",
    "rolling_restart_stalled": "bots",
    "signin_restart_failed": "bots",
    "start_cut_off": "bots",
    "start_pane_unreadable": "bots",
    "work_resume_failed": "bots",
    "key_problem_opened": "bots",
    "key_problem_reminded": "bots",
    "key_problem_recovered": "bots",
    "key_unverified_reminded": "bots",
    "key_changed": "bot",
    "heavy_slot_unreleased": "previous.bot",
    "heavy_slot_ticket_dropped": "ticket.bot",
}

# ---------------------------------------------------------------------------
# Phase 2b: the metric-name registry (§9b MetricSample — open registry,
# warn-on-unknown at ingest, additions by PR). Units live HERE, never on
# rows. Seed = the spec's walked list (§9b Emitters paragraph).
# ---------------------------------------------------------------------------

METRIC_NAMES: dict[str, dict] = {
    "host.load": {"unit": "load", "description": "1/5/15-min load triplet"},
    "host.mem_available_mb": {"unit": "MB", "description": "available RAM"},
    "host.disk_free_gb": {"unit": "GB", "description": "free disk"},
    "host.thermal_flags": {"unit": "flags", "description": "Pi vcgencmd thermal"},
    "host.undervoltage": {"unit": "bool", "description": "Pi undervoltage flag"},
    "host.boot_time": {"unit": "iso8601", "description": "last boot instant"},
    "host.job_ran": {"unit": "run", "description": "one sample per machinery run"},
    "host.plane_wal_bytes": {"unit": "B",
                             "description": "size of the plane's WAL; over"
                                            " 4 MiB means a reader is holding"
                                            " a snapshot (#1905)"},
    # #1644: what splits load into CPU and IO (Linux /proc; absent elsewhere)
    "host.swap_used_mb": {"unit": "MB", "description": "swap in use"},
    "host.swap_pages": {"unit": "pages",
                        "description": "pages swapped in and out since boot"
                                       " ({in, out}; a rate is the difference"
                                       " of two samples)"},
    "host.procs": {"unit": "procs",
                   "description": "processes runnable and blocked on IO now"
                                  " ({running, blocked})"},
    "host.cpu_ticks": {"unit": "ticks",
                       "description": "iowait and total CPU ticks since boot"
                                      " ({iowait, total}; the iowait share is"
                                      " the ratio of their differences)"},
    "vault.behind": {"unit": "commits", "description": "behind upstream"},
    "vault.ahead": {"unit": "commits", "description": "ahead of upstream"},
    "vault.last_fetch_age_s": {"unit": "s", "description": "age of last fetch"},
    "vault.fetch_failed": {"unit": "bool",
                           "description": "a failed fetch must never render"
                                          " as up-to-date"},
    "vault.sync_result": {"unit": "state",
                          "description": "ok, warning or failed; a warning is"
                                         " a sync that succeeded but left"
                                         " files uncommitted or whose commit"
                                         " did not take (#3308)"},
    "bot.session_up": {"unit": "bool", "description": "tmux session alive"},
    "bot.bridge_up": {"unit": "bool", "description": "telegram poller alive"},
    "bot.rc_ok": {"unit": "bool", "description": "remote control live"},
    "bot.pane_last_change_age_s": {"unit": "s", "description": "pane activity age"},
    "bot.heartbeat": {"unit": "run", "description": "keepalive heartbeat"},
    "bot.rss_mb": {"unit": "MB", "description": "resident set size"},
    "env.key_state": {"unit": "state",
                      "description": "the key check's answer for one bot's key:"
                                     " its name, level, result, any other value"
                                     " at fault and its problem; never a value"
                                     " (key_problems, #3400)"},
}

# ---------------------------------------------------------------------------
# Where an event of each family is stored. Here, on the standard library alone,
# because a reader with no installed packages needs both.
# ---------------------------------------------------------------------------

#: Families with a table of their own; every other family lands in `events`.
#: Public: the trust surface derives its emitter-coverage roster from it (a
#: hand-list drifted at birth, #1393).
CONSTRUCT_TABLES = {
    "communication": "communications",
    "work_item": "work_items",
    "assignment": "assignments",
    "workstream": "workstreams",
    "registry_snapshot": "registry_snapshots",
    "metric_sample": "metric_samples",
}

#: Wire family -> physical events.kind where the two DIFFER, the spec-ruling-#8
#: fact (`workstream_event` is the one suffixed wire name) declared ONCE. The
#: insert mapping, duplicate-replay verification and request proof read it; F4
#: was a second site missing the mapping.
WIRE_TO_KIND: dict[str, str] = {"workstream_event": "workstream"}
