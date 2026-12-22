# Visible gates: audit and implementation boundary

Audit date: 2026-11-03. This inventories what core answers about a gate, the
canonical CLI reads and the shipped switch registry. It is an audit, not a new
permission registry or a claim that every deployment has been upgraded. The website
owns every screen and its own gates; they are not listed here.

A blocked answer must name its known prerequisite, explain why content is absent,
and give the next supported action. A successful empty read is different from a
refused, unavailable or unfinished read. A screen shows the decision the gate already
returned; it must not reconstruct authority of its own.

## Connected answers

| Gate family | Disposition | Decision source |
| --- | --- | --- |
| Owner pairing and workspace binding | Explicit owner states: pairing required, waiting for local approval, sign-in required, expired and refused. | `plane/owner_pairing_http.py`, `plane/owner_connected_http.py`, `plane/owner_access.py`. |
| Pairing allegedly disabled | Deferred: the connected protocol does not advertise a typed `pairing_disabled` state, and a generic denial/404 cannot establish it. | No inferred state or new unauthenticated authority disclosure. |
| First-team approval, goal and preview prerequisites | The setup state names the current missing approval, goal, preview or receipt step. | `plane/owner_setup.py`. |
| Read timeout, partial coverage, truncated history or genuinely empty data | Separate states per computer. Older hosts cannot be described as complete task history. | Canonical task-page result. |
| Message, nudge, feedback and permission-decision grants | Per-capability status. Read access does not imply action access. Permission decisions remain separate from ordinary action grants. | `plane/owner_access.py`, action context. |
| Invalid task action, absent current recipient or unknown action receipt | Refused or reported as unknown; no guessed manager, replacement request or replay. | Canonical action context and receipts. |

## CLI, reports and operational switches

| Gate family | Disposition | Decision and presentation source |
| --- | --- | --- |
| Task recheck held by repeat interval, escalation or unknown delivery | Fixed: plain previews/results report held, waiting and uncertain counts/IDs. A replay says it has no fresh selection. These cases cannot print a false empty queue. | `task_recheck.py` selection and `commands/task_recheck.py`. |
| Armed opt-in switch described as off | Fixed: tables describe the shipped default separately from resolved on/off/unknown state. Summary counts use the same resolved rows. | `switches.py` `SwitchState`, table and summary. |
| Structured switch action guidance | Fixed: JSON includes the same derived label/arm/disarm properties as plain output, including optional-package overrides. | `commands/host_doctor.py` and `SwitchState` properties. |
| Unknown/unreadable switch observation in fleet status | Fixed: unknown rows and resolver failure remain visible with an inspection remedy. Native bot observations stay separate; a single-bot status does not gain a switch probe. | `commands/status_read.py`, `status.py`. |
| Owner-service prerequisites in switch arming guidance | Fixed: the host enrollment carrier includes the registry's existing extra configuration requirements. No enrollment or grant is performed. | `switches.py` carrier formatting and `config_extra`. |
| Disabled host job declaration/run | Included: show effective declaration separately from native execution and explain the existing disabled gate and inspection path. | `commands/host_jobs.py`, existing `host_job_operations.py` admission. |
| Recorded interrupted host activation | Included: plain status retains recorded interruption/recovery information and distinguishes an unsupported recovery step. It does not infer safe resume authority. | `commands/host.py`, canonical release/status result. |
| Withheld, truncated or unsupported report content | Included: plain output retains safe decoder reasons and explains future-capture limits; unknown storage remains unavailable, not empty. | `commands/report_read.py`, `report_payload.py`. |
| Malformed authored configuration | Included: safe file/line/column and validation guidance; no authored scalar, credential or arbitrary exception text is printed. | Config validation/explain adapters and existing parser metadata. |
| CLI root/fleet/generated identity and active frozen configuration | Existing refusal-versus-empty contract retained. **Deferred:** several adapters collapse distinct scope/schema failures to generic unavailable/conflict. Preserving finer causes safely needs a typed cause/remedy contract; forwarding arbitrary exception text can expose configuration or SQL. | `context.py`, `active_config.py`, `runtime_admission.py`, read-command adapters. |
| Plane absence, schema, pending/uncommitted queue | Existing source/status results preserve absent/unreadable/null and staged-versus-committed. No read initializes or migrates a database. Generic adapter cause loss is deferred above. | `plane/schema_state.py`, source state and plane status commands. |
| Native operator/interactive approval | Existing explicit refusals retained. No bypass, same-UID security claim or newly granted access. | `commands/operator_context.py`, `commands/host_owner.py`. |
| Reports, acknowledgements and task/assignment reads | Existing scope/cursor/identity refusal results retained; only a successful read can be empty. | Report/task read/write adapters and canonical reducers. |
| Degraded brief work/alerts/workstreams | Existing degraded/unknown sections retained instead of empty work or zero unacknowledged reports. | `brief.py`. |
| Explicitly disabled scheduled export/recheck | Existing OFF/no-work consequences retained. A successful no-op is not reported as performed work. | Session export and task recheck command gates. |
| Shared runtime opt-out flags | Existing central guard prints the flag, consequence and restore-default action. | `_runtime_scripts/lib-common.sh` `switch_is_on`. |
| Recording silencer in hot hooks/harnesses | Intentionally retained: repeated hook notices would flood output, and harness recording suppression must stay silent. Operator visibility is provided by switch registry/status rather than each suppressed sample. | Recording silencer and switch observation. |
| Credentials and environment tiers | Existing absent/empty/unknown/tier states retained without values. Stored credentials do not establish provider readiness. | `credentials.py`, config explain and doctor. |
| Optional sibling/package/platform capabilities | Existing missing-extra, parked/not-built, unprobeable and platform-disabled explanations retained. No probes for sibling contracts that are not shipped. | Switch registry, compatibility floor and doctor. |

## Shipped switch coverage

All 32 switches below use the existing registry/resolver and shared table/JSON
presentation. This list is an audit index, not a second definition of defaults,
arming steps or runtime state. Those remain in `claudlobby/switches.py`.

| Area | Switches audited |
| --- | --- |
| Session and context | `session-export`, `claudna-session-summary`, `claudna-harvest`, `claudna-precompact-reflect`, `boot-brief` |
| Work loop | `task-recheck`, `manager-checkin`, `worker-unassigned`, `code-audit-sweep` |
| Plane and recording | `plane-expire`, `plane-recording`, `plane-daemon`, `plane-view`, `plane-owner`, `plane-host-probe`, `plane-prune`, `plane-prune-system-events`, `registry-scan` |
| Lifecycle and transport | `pane-send-chunking`, `spindown-receipt`, `claude-staged-update`, `boot-capture`, `boot-capture-stamp`, `keepalive-limit-resume`, `weekly-worker-restart` |
| Integration and policy | `mcp-package-probe`, `vault-sync`, `update-siblings`, `shared-config-isolation`, `heavy-slot`, `public-write-guard` |

## Validation and limits

The changed gate families extend existing focused tests: task recheck; switch
resolution/doctor; fleet/host/job status; report reading and configuration
diagnostics. Shared switch tests exercise each registered carrier and
the on/off/unknown rendering contract without creating 33 independent harnesses.

The real hosts keep their existing settings and runtime versions. This source
audit does not certify native cold start, grant changes, activation, message
delivery or every possible deployment-specific failure. Those require their own
bounded acceptance evidence; unknown outcomes are never resent to obtain it.
