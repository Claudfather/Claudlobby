# The Observable Plane — design v2 (reconciled)

> **Status, audited 2026-12-22: IN PROGRESS.** Phases 0–2 shipped, and Phase 2b's registry lane ([#1403](https://github.com/Claudfather/Claudlobby/pull/1403)). Phase 4's browser pages were built and then deleted on 2026-12-22; screens now belong to the website ([website boundary](../architecture/website-boundary.md)). Not built: Phase 3 (runtime traces) and Phase 5. Phase 6 is partly built.

**Status:** WORKING SPEC — v2.1 (2026-08-24: second external review reconciled — 10 implementation-blocking findings amended; see §2 round-2 note, §9d defect appendix, and the review closure table in the session record).
**2026-08-28 docs-audit addendum:** Phase 1 (semantic kernel) and Phase 2 (ingest daemon/shim + five doors dual-write) have since shipped against this spec — commits `b696603` (#1341), `df43c70` (#1345, PR-A), `c34f12d` (#1372, PR-B), `039ede4` (post-merge gauntlet fixes); see §18 for per-phase status and `CHANGELOG.md` (`[Unreleased]`) for the detailed outcome record. This spec remains WORKING for the unbuilt phases (2b, 3–6); it is not itself "completed." All 265 `tests/test_plane_*.py` tests pass as of this addendum (verified unsandboxed, 2026-08-28).
Prior status: WORKING SPEC — v2, supersedes `2026-08-17-observable-plane-design.md` (kept as audit trail). Produced by reconciling an external implementation-grade review (2026-08-18) into the design walk; every factual claim in that review was independently verified before adoption (repo drift, landed commits, LangSmith plugin, Deep Agents capabilities, all five OTel trace-context specifics). Baseline: `origin/main` @ `e3b6347` — **not** the 56-commit-stale checkout v1 was written against.
**Session:** `8ad2aa7e…` ("OBSERVABLE PLANE DESIGN"; id truncated — the repo is public and full session UUIDs are scrubbed per the house identifier rule).
**Lineage:** #974 (mission epic) · #264 (observability play) · #886 (central logging epic) · #904 (`claudlobby brief` — **landed**, `0cbca28`; the plane consumes it, never duplicates its joins) · dispatch `--type` gating (`d9c40b7`) · supersession (`a3644ca`, `36eb7a4`) · 2026-07-30 system review (write-rich/read-starved).

---

## 1. Thesis

Claudlobby's important state exists **between** independently running agents and **around** their processes: who asked whom to do what, whether it reached them, what role each actor held, what happened across restarts, which commitments remain open, what changed, which facts are trustworthy.

The observable plane is first an **organizational flight recorder**. The cockpit is a projection over it. Positioning (not an exclusivity claim): *LangSmith observes the work; LangGraph orchestrates the work; Claudlobby governs the standing team doing the work.*

**Build and own:** stable host/actor/instance/session identity · communication intent · transport attempts and acknowledgement · task/work-item lifecycle · workstream lifecycle · supervision/process lifecycle · declared topology vs observed interaction · provenance, gaps, trust state · (later) deliberation, dissent, decisions, outcomes.
**Adopt/integrate:** Claude Code's native OTel export · standard trace/span/message identifiers · OTel messaging semconv · LangSmith as an optional trace/eval surface (piloted, never automatic) · framework runtimes (LangGraph / Deep Agents / Agent SDK) as *possible future execution backends* behind an execution-adapter seam — never as substitutes for the domain model.
**Defer:** library navigator · equipment UI · utilization dashboards · PWA polish · org-chart polish · broad terminal integration · management verbs beyond the eventual equip verb.

## 2. Decision forks — LOCKED

| # | Fork | Ruling |
|---|---|---|
| F1 | Placement | Inside claudlobby (`plane/` subsystem, `claudlobby plane` command); contract-first so extraction stays cheap |
| F2 | Stack | FastAPI daemon + React/Vite static assets; Pydantic v2 contracts → JSON Schema → generated TS types (CI-verified); no ORM; versioned `.sql` migrations |
| F3 | Storage | SQLite WAL, one db per host, outside any vault working tree; nightly `.backup`; FTS5 over permitted content only |
| F4 | Two-lane rule (v2 wording) | **Declare durable organizational configuration in git. Record runtime facts and operational commitments as append-only domain events in SQLite. Build all current state as projections.** |
| F5 | Teams | **Preserve optional groups.** Fleet = deployment/policy/supervision boundary; group = optional logical layer inside a fleet, hidden in UI when a fleet has exactly one; `fleet.manager` scalar lands; `reports_to`/`manages` remain the topology surface. The team=fleet collapse is rescinded; no schema removal |
| F6 | Workstreams | **Migrate to events + projection**: the `workstreams` construct + workstream-kind events; `workstreams.json` becomes a rebuildable compatibility projection during transition, then retires; `workstream-update.sh` becomes a door shim |
| F7 | Privacy default | Shipping default: metadata + redacted preview; full bodies **opt-in per fleet** (fleet.yaml surface, no-silent-switches). **Operator estate ruling: full bodies day one on all fleets**, alias-only exports, raw identifiers separated from presentation |
| F8 | v1 UI cut | Attention queue + lifecycle timeline (the channel) + trust/gaps surface + thumbnail grid + one read-only live pane. Everything else deferred (§16) |
| F9 | Communications truth | Intent/attempt/ack split (§7); **no `delivered` for tmux, ever** — `pane_submitted` + acknowledgement; at-least-once with idempotent handling; explicit `unknown`. **v2.1 (round-2 F5): SINGLE ack** — the transmission `recipient_acknowledged` row is the one acknowledgement fact; `task.receiver_acknowledged` is DELETED from the task vocabulary and activation derives via assignment.dispatch_msg_id → communication → acked transmission (the dual-row choreography had a crash window between the two rows and no unique ack key); `accepted`/`rejected` remain as distinct responsibility facts |
| F10 | Identity | Minted uids; names are aliases (§4) |
| F11 | Vocabulary | Two axes: `message_class` × `command_type` (§7), reconciled with landed `--type` semantics |
| F12 | Snapshots | Keyframes for slow-changing resolved state only; volatile telemetry to metric_samples (§9) |
| F13 | Vault layout | `local/` is the primary vault (Claudron-made, e.g. `<operator>-claudron-vault`) gaining a `fleets/` namespace; N secondary mounts under `vaults/` (gitignore already landed upstream); graduation ladder root-mode → `vault init` → remote |
| F14 | Terminology | Host = the machine, THE container (Host → Fleet → Bot); "system" = the claudlobby install only; rename PR **off the critical path** |
| F15 | Sequencing | Substrate before UI; phases §18; vocabulary/layout/teams PRs never block the semantic slice |
| F16 | Physical shape (v2 — first-principles re-ruling 2026-08-23, supersedes the 2026-08-19 typed-per-family ruling) | **Constructs + one events log.** Typed tables for the constructs the system works with — `communications`, `work_items`, `assignments` (né task_attempts), `workstreams` (né workstream_contracts — the contract row IS the workstream), `registry_snapshots`, `metric_samples`, `identity_registry`, `ingest_ledger` — plus **ONE `events` stream** logging what happens to them: kinds `transmission` (né communication_attempts) · `task` · `workstream` · `system` · `declaration`. Shared typed ref columns, per-kind conditional vocabulary CHECKs, per-kind JSON `detail` tails, partial indexes per hot kind. 13→9 physical tables; five concepts unchanged; every walk ruling preserved (crash-correctness: the communication construct is written before its first transmission event; registry-stamped severity: sparse column on kind=system; samples retention: own table). Renames dissolve the "attempts" double-duty defect (an assignment is a contract; a transmission is a log row). Decided by 7-dimension matrix (plan file, session record); flip condition: the per-kind parity test proving untestable. (The former Pi-pathology flip condition is **RETIRED** — §19.8: hardware measurements inform budgets and process choices, never model shape.) **v2.1 (round-2 F3/F7): NULL-safe require-AND-forbid CHECK** — SQLite passes NULL CHECK results, so every kind branch must explicitly require its columns NOT NULL and forbid off-kind columns IS NULL; contracts, DDL constraints and tests derive from ONE kind manifest (`KIND_MANIFEST` in contracts), verified by an executed accepted/rejected INSERT matrix against the INSTALLED schema, never by regexing source. **Promoted columns**: `attempt_no`, `carrier_ref` (Telegram reconciliation/dedupe), `deadline`, `successor_id`, `renewed_until` become real columns; `destination` stays in detail and is classified sensitive; workstream/system partial indexes added. Fallback if the manifest-generated CHECK proves intractable: typed event tables behind an `events_union` view |
| F19 | System-event vocabulary | **Warn-on-unknown registry** (ruled 2026-08-20): known set seeded from observed emitters + `events.py` CRITICAL_TYPES; unknown types still INGEST, counted in trust metrics, surfaced by doctor; #903's SSOT tightens the registry later. Deliberately asymmetric with communications — communications callers are our doors (bugs loud), system-event emitters are the whole estate (never lose a machinery event to a new script) |
| F20 | Metric-sample shape | **Generic samples table** (ruled 2026-08-20): subject uid + registry-governed metric name + JSON value + status flag; new probes need no migration; hot metrics promote to indexed generated columns on evidence; the aggressive-retention lane |
| F21 | Workstream vocabulary | **Mirror the task model** (ruled 2026-08-20): contract row IS "opened"; events = `progressed, renewed, blocked, unblocked, closed, archived, plan_linked, plan_unlinked`; status always derived; `workstream-update.sh` verbs map 1:1 in the door shim. **v2.1 (round-2 F10): the door carries semantics F21 missed** — `--next` (next-step text on open/progress) and close dispositions `done\|abandoned`; the model gains `next_step?` in detail on progressed/renewed and `disposition (done\|abandoned)` in detail on closed — mapped 1:1, nothing lost |
| F17 | `blocked` semantics | **Two events**: `blocked_waiting` (nonterminal — assigned, cannot progress) and `returned_blocked` (terminal — responsibility back to manager). Legacy `blocked` reports map to `returned_blocked`; existing overdue-matching behavior preserved exactly, no silent change (ruled 2026-08-19) |
| F22 | Trust posture v1 (round-2 F9 — the missed concern class) | **Same-user local trust, hardened at the edges, honestly disclosed.** v1's writers are the operator's own local processes; the trust boundary is the UNIX user — enforced by 0700 directories / 0600 files (db, WAL, SHM, spool, quarantine, backups), NOT by caller authentication, and the spec says so rather than implying more. `emitter`/aliases are recorded as CLAIMS with `source_ref` provenance; lazy-minted identities stay `provisional` until the registry confirms them (the doctor lists them — a spoofed alias is VISIBLE, not prevented, in v1). Input hardening ships now: anchored id patterns (`\A…\Z`), NFC-collision rejection in canonicalization, quarantine restricted to validated spool basenames. The direct-writer-vs-socket-daemon decision (§5) now carries a SECURITY axis alongside performance: the socket daemon with SO_PEERCRED is the upgrade path to authenticated emitters and a structurally append-only (daemon-only-write) db; multi-user or network exposure REQUIRES it |
| F23 | Capture-policy enforcement (round-2 F8) | **Privacy is resolved from trusted config, never from caller input.** The emit spine resolves each fleet's capture mode from plane config (fleet.yaml-surfaced, no-silent-switches); a caller-supplied `privacy` field is validated AGAINST it — in metadata mode bodies are DROPPED at the door (hash+bytes retained), never stored-because-supplied. Every content-bearing field carries a registry classification (§11 table); caps are BYTES not characters; spool entries hold the already-policy-applied envelope (never a fuller body than the db would keep) |
| F18 | Backfill posture | **Clean epoch + selective import** — new trustworthy epoch at cutover; dispatch-log + report-back rows (task-id-bearing) imported with `source=legacy`, deterministic import ids, confidence markers; ambiguous history stays read-only legacy; task closure never inferred (ruled 2026-08-19). **v2.1 (round-2 F10): representable from day one** — the physical envelope carries `origin (live\|legacy)`, `import_batch?`, `confidence?` so the importer needs no schema change |

Remaining Phase-1 items (technical, owned by the implementation plan — no further operator rulings required): §19.

## 3. Identity model

Minted, immutable uids; every human-readable name is a mutable alias.

- `host_uid` — UUID minted once, stored outside mutable config (e.g. `state/host-uid`); aliases: hostname, MagicDNS name, operator label.
- `fleet_uid` — stable logical fleet identity (survives rename/move).
- `actor_uid` — the logical specialist (survives sessions, restarts, host moves).
- `bot_instance_uid` — one installed/supervised runtime instance of an actor on a host.
- `session_uid` — one Claude Code session/incarnation (joins to transcript + OTel `session.id`). **Minting is DERIVED, not random** (2026-08-24): `sess_` + first 32 hex of sha256(platform session id) — any emitter (bash included) computes it without a registry lookup, the mapping is stable, and no registry row is required (Phase 2b may register sessions for first/last-seen). **[2026-10-04 amendment, #2145 P1]** The derivation is keyed by `(agent_cli, session_id)`: the material is `session_alias(id, agent_cli="claude")` — the raw id for `claude`, `"<agent_cli>:" + id` for any other agent CLI (#2145 F2; the parameter spelled `agent_cli` 2026-10-06, the rule unchanged) — and `derive_session_uid(id, agent_cli)` composes it; both are one function each in `plane/ids.py`, and a `claude` uid is byte-identical to the derivation above.
- `vault_uid` — one mounted vault (primary or secondary); its name and remote are aliases.
- `project_uid` — one declared project (projects.yaml, grain `(fleet, key)`); the kebab key is its alias.
- `library_item_uid` — one library item at grain `(category, name, source_tier)`; equipment lists resolve to these.
- `process_uid` (optional) — one OS process lifetime. **[2026-10-04 amendment, #2145 P1]** `process_uid` is unminted after #2145 P3 retires the SessionStart hook, its only minter; the `proc_` prefix stays registered so historical rows classify. Concurrent resumes are not distinguished by the plane — the OTel join is by the normalized session attribute (#2145 P2), not by process.

`bot:<fleet>/<name>` survives as the **composed alias** — it is what bash doors stamp and humans read; ingest resolves alias→uid against the registry at write time. Group membership (F5) is registry data on the fleet payload, not identity. Global uniqueness is designed now even while the first db is one-per-host.

## 4. Common event envelope

Every authoritative observed fact carries: `event_id` (globally unique, **minted before any insert attempt**) · `event_type` · `schema_version` · `occurred_at` (producer time) · `observed_at` (**non-null exactly when the emitter reports another system's past fact** — bridge-inbound carrier timestamps, log-derived detections like dmesg SD stalls, legacy import, the OTel adapter; null asserts first-handedness; stamped by the emitter at emit time — **reads never write**, and spool lag deliberately does NOT use it, being visible as ingested_at − occurred_at) · `ingested_at` · `ingest_seq` (explicit local ordering authority — `rowid` is never the public cursor; API cursors are opaque) · `host_uid` · `fleet_uid?` · `actor_uid?` · `bot_instance_uid?` · `session_uid?` · `msg_id?` · `work_item_id?` · `assignment_id?` · `workstream_id?` · `deliberation_id?` (reserved seam; entity is Phase 5) · `correlation_id` · `causation_id` · `trace_id?`/`span_id?` · `source`/`emitter` · `source_ref` · **`origin` (live|legacy, NOT NULL default live) · `import_batch?` · `confidence?`** (round-2 F10/F18) · payload · field-level privacy classification (§11 registry; the `privacy` COLUMN exists on communications only — v2.1 correction, the earlier 'classification on every envelope' overpromised).

Physical form: RULED (F16-v2 — constructs + one events log). **The wire request (`EmitRequest`) carries the full shared envelope** — `occurred_at?`, `observed_at?`, `correlation_id?`, `causation_id?`, `trace_id?`/`span_id?`, `origin`/`import_batch?`/`confidence?` — so every family can carry causation links (round-2 F4; the v2.0 wire shape stranded them on one payload). The optional ids above are the LOGICAL envelope; physically, the 17 shared columns sit on every Lane-B table and the optional ids are family/kind columns where meaningful — the complete physical inventory is §9d. Column naming avoids reserved-looking SQL (`sender_id`/`recipient_id`, never `from`/`to`).

## 5. Write spine

Doors → `claudlobby emit` (single event) **or `claudlobby emit-batch` (one atomic unit of work — validated all-or-nothing, ONE transaction; the dispatch door's work_item + assignment + communication commit together through it, satisfying §7's atomicity)** → validation → parameterized INSERT built FROM COLUMN LISTS (hand-counted placeholder arithmetic is banned — round-2 F1) · `ingest()` is the SOLE transaction owner (helpers it calls never manage transactions — the nested-`with` early-commit class, round-2 F1) · infrastructure failure → spool (§10); **contract violation fails loudly at the caller**; a downgrade refusal (db newer than code) is NEITHER — it exits loudly and is never spooled (round-2 F6). Invariant (v2 wording): **authoritative facts are immutable append-only events; mutable queues and caches may exist but are never the historical source of truth.**

Performance gates before the implementation locks (§14): the repo has already measured the hazard class on the Pi — 137 ms Python spawn vs 3.5 ms prefilter (`mention-rewrite` notes). The CLI contract stays stable; the implementation may be a direct lightweight writer, a Unix-socket ingest daemon, or opportunistic spooling — **decided on BOTH axes: the §14 Pi benchmarks AND the F22 security axis** (the daemon is the path to authenticated emitters; performance alone no longer settles it). The authoritative write path and spool drain **must function without the UI daemon**.

## 6. Model catalog (lanes)

**Lane A — declared (files, git):** fleet.yaml (per fleet; groups optional per F5) · projects.yaml (per fleet) · **system.yaml — PACKAGE tier, not the operator's** (verified 2026-08-23: the live file is `claudlobby/system.yaml`, tracked, resolved from the package dir; header says "package-owned and pristine"; operator edits dirty the checkout and `repo_pull_blocker` then BLOCKS updates — a loud fence, not a silent clobber; operator intent rides fleet.yaml overrides; package-tier movement is exactly snapshot situation-1: changed payload hash, unchanged vault_rev) · `.env` (never in git; `${VAR}` names only) · templates (OSS git = schema history). **NAMED DESIGN ITEM — the missing host construct: `vault hosts/<host_uid>/system.yaml`** (promoted from follow-on 2026-08-23; two walks have hit this wall). Today host-scoped operator intent is fragmented: package tier (immutable), host `.env` (secrets only), and fleet.yaml awkwardly arming HOST jobs (update-siblings — which of four fleets speaks for the host?). The hosts/ construct gives per-host operator declarations a versioned vault home: fresh machine = clone vault → setup-system reads declared host config; the Host card's system facet gains real declared-vs-package provenance.

**Lane B — observed (append-only, envelope-bearing):**

**Physical mapping (F16-v2)** — family names below remain the model's logical vocabulary; each lives either as its own construct table or as a `kind` on the one events stream:

| Family (logical) | Physical home | Grain |
|---|---|---|
| `communications` | own table (msg_id PK, body, FTS) | one semantic message (§7) |
| transmissions | `events` kind=`transmission` | one carrier try per row: send_attempted → pane_submitted/carrier_accepted/failed → recipient_acknowledged (§7) |
| `work_items` | own table | durable objective (§8) |
| `assignments` | own table (né task_attempts) | one actor's assignment of an objective (§8) |
| task events | `events` kind=`task` | work lifecycle happenings (§8) |
| `workstreams` | own table (né workstream_contracts; the contract row IS the workstream) | one campaign (F6) |
| workstream events | `events` kind=`workstream` | campaign happenings incl. plan_linked/unlinked (F21) |
| system events | `events` kind=`system` | machinery detections (F19; registry-stamped severity) |
| declaration observed | `events` kind=`declaration` | `revision_seen` / `scan_completed`; subject = vault\|host kind+uid pair, alias optional (§9) |
| `registry_snapshots` | own table | entity keyframes × observed change, tombstones (§9) |
| `metric_samples` | own table (the volume/retention lane) | one level sample, 30d raws (F20) |
| `session_digests` · `session_usage`* | own tables | existing schemas; *usage pending the OTel pilot (§12) |

**Lane C — derived (rebuildable, never authoritative):** current-registry projections (hash-verified against files) · SCD2 views · task-status view (evidence-based activation, §8) · workstreams.json compatibility projection (transitional) · presence rollups · trust metrics (§15) · interaction-density graph (§16 — explicitly **not** "observed org": message volume shows interaction, not authority; rendered as time-windowed density beside declared topology, never overriding it).

## 7. Communication model

**Communication is the base class; task is a decorator** (unchanged). One universal door (`communication-send`) is the only serializer; task machinery is an optional module it invokes.

**Intent** (immutable): `msg_id` · `sender_id` (+ `sender_session_uid?` — the transcript/OTel join, populated when the door knows its session) · `intended_recipient_id` · `message_class` · `command_type?` · links (`work_item_id`/`assignment_id`/`workstream_id`/`deliberation_id?`) · `reply_to_msg_id?` · `supersedes_msg_id?` · cancellation target? · body or redacted-body reference (per F7 classification) · `body_bytes`/`body_sha256`/`truncated` · created time · correlation/causation · idempotency key.

**Transmissions** (events kind=`transmission`, append-only): `msg_id` (ref) · `attempt_no` · `carrier` (`tmux` | `telegram-tgpost` | `telegram-bridge`; typed column, CHECK'd) · state in the stream's `event` column: `send_attempted → carrier_accepted | carrier_queued | pane_submitted | failed | unknown`, plus `recipient_acknowledged`, `duplicate_suppressed` (`carrier_queued` added PR-B per §6b #7 — the TUI accepted the payload but a busy turn parked it; accepted-not-consumed is NOT activation) · detail JSON carries `destination`, `carrier_ref` (e.g. Telegram message_id), `error`. **No transmission id** — a log row's identity is its `event_id` (the old trx id was an entity-era relic, killed in the 2026-08-24 column review). Telegram API acceptance = carrier accepted, nothing more; `pane_send_verified` establishes submitted, never receipt.

**Delivery contract:** at-least-once intent/attempt recording, idempotent `msg_id` handling, explicit `unknown`, recipient acknowledgement required for task activation — **the transmission `recipient_acknowledged` row IS the single acknowledgement fact** (F9 v2.1; no task-side echo exists). Intent + task contract are created atomically in SQLite **before** transmission, via the batch unit of work (§5). **Multi-part carriers (round-2 F10):** the Telegram bridge chunks one message into several API sends and can fail after some parts — each part is its OWN transmission event (`detail: {part_no, part_count}`), so partial delivery is expressible, never collapsed.

**Vocabulary — two axes** (reconciled with `d9c40b7`, where only `task` mints):
- `message_class`: `task_request, report, question, answer, alert, notice, briefing, nudge, acknowledgement, chat, config_change, raw_control`.
- `command_type` (optional): `task, cancel, compact, restart, query` — the landed dispatch `--type` set; extension governed where that vocabulary lives. **Provenance ruling (§6b #5, PR-B):** `command_type` is DOOR-FLAG provenance only — stamped from the flag the door was invoked with, never parsed out of payload text; a freeform dispatch carries NULL, and a NULL on a legacy/pre-doors row means *unrecorded*, not *no command*.
- `decision` remains reserved for Phase 5.

**Misroute detection** stays in the door (warn at send time: report-shaped content to a human-channel recipient while a joined attempt sits unclosed) and in derived views.

**Carriers in v1.0:** tmux doors, `tg-post` shim, **bridge outbound and inbound** (the operator appears in their own stream).

**Separation & keying (2026-08-20 walk ruling).** ALL communications route to `communications`; it records communication facts only — outcomes live in the events stream (kind=`transmission`), task semantics in the task tables, with exactly two nullable link ids on the intent. The write order is fixed and sequential in concept: task machinery first (contract rows exist before anything references them), intent second, transport third; whether contract+intent share one SQLite transaction is a storage detail — separation lives in tables and writer modules, never in transaction boundaries. `msg_id` is the communication id and the table's PRIMARY KEY. Party keying: aliases are namespaced text (`bot:<fleet>/<name>` · `operator` · `system:<job>` · `telegram:<alias>` · `human:<user>` (#1402 — the operator and any group member as first-class actors; the `human:` prefix is the namespace guard against alias forgery) · future `slack:<team>/<channel>` · `broadcast:<fleet>`) resolved at ingest to `sender_uid`/`recipient_uid`; the carrier-native raw address rides `recipient_raw` (sensitive). Extensibility asymmetry: a new recipient NAMESPACE costs nothing (alias string + registry row); a new CARRIER is a code+migration event, because a carrier exists only when a door can move bytes and emit attempt evidence. Task closure never rides communications: tool-call doors emit `completed/failed/returned_blocked`; hooks and sweeps emit what no tool call sends (`orphaned_by_session_loss`, `expired`).

## 8. Task model

Work items carry two nullable WHERE-axis fields pointing at existing Lane-A vocabulary (2026-08-20 walk): `repo` (owner/name) and `project_key` (the projects.yaml slug — the tier map the sprint path already joins repo→project through). On work_items ONLY: attempts inherit the objective's target, events reference the item, communications stays communication-facts, workstreams span repos (coverage derives). Enables derived tier-vs-closure and scope-misroute flags.

Three-level split: **`work_item_id`** (durable objective) → **`assignment_id`** (one assignment to one actor/instance; reassignment and retry mint new attempts) → **`msg_id`** (one communication carrying it).

Event vocabulary (events kind=`task` — 20 as of PR-B: the v2.1 nineteen plus `supplied_id_not_open` per §6b #6, the join-anomaly fact the report door already names; recount ruled 2026-08-25 — the pre-deletion tuple was 20, mis-counted as 19 from the start): `dispatch_intended, transmission_failed, dispatch_submitted, accepted, rejected, progress, blocked_waiting, returned_blocked, resumed, completed, failed, cancelled, deadline_changed, superseded, reassigned, retry_created, orphaned_by_session_loss, recovered_after_restart, expired, supplied_id_not_open`. (`contract_created` deliberately absent — the work_item/assignment row IS the creation; `blocked` split per F17; **`receiver_acknowledged` DELETED per F9 v2.1** — acknowledgement is the transmission row, and activation derives through the join, closing the dual-row crash window.)

**The tracker boundary (2026-08-24 walk ruling — the "are we rebuilding Linear?" question, answered).** The task model is shape-isomorphic to a tracker (workstream≈epic, work_item≈issue, assignment≈assignee-made-first-class) because the domain is the same — but its ROLE is the flight recorder of execution, never a planning surface: rows are append-only observations with derived statuses (no grooming is possible because no UPDATE exists), it records what no tracker can see (pane delivery, acks, session-loss orphaning, misroutes), and it links outward to the human trackers (repo/project_key, plan refs, pr_url, #NNN) rather than absorbing them. **Rebuilding-Linear tripwires** for the management-verbs phase: grooming verbs, priority/estimate fields, board UI, human backlog workflows — if wanted, integrate with a tracker; never grow one. (The trace-layer twin of this rule is §12's "don't rebuild LangSmith.")

**Activation is evidence-based** (derived, never stored): contract exists ≠ active — the chain is `assignments.dispatch_msg_id → communications.msg_id → events(kind=transmission, event=recipient_acknowledged)`, with a **monotone reducer: terminal states dominate** (a late-replayed ack can never reopen a completed/cancelled attempt — round-2 F5). Derivation is two-level — attempt status (created-not-sent → dispatch-failed / pending-unacknowledged → open[-blocked] → closed(reason)) and item status over all attempts (done / active / stalled) — with **overdue and orphaned as overlay flags, never states**. `task_events.successor_id` links reassigned/retry_created to the successor attempt (and superseded to its superseding id); `task_events.session_uid` names the session the event concerns (reporter's for reports, the lost one for orphaned/recovered). Authored bodies (work items) REJECT over-cap as contract violations; only relayed content (communications) truncates-with-proof. `created-not-sent → submitted-unacknowledged → accepted/open → …closed`, with `dispatch failure` and `overdue`/`orphaned` distinguished. Supersession is a landed runtime fact (`a3644ca`/`36eb7a4`) and is first-class here.

`blocked` semantics: RULED (F17) — `blocked_waiting` (nonterminal) vs `returned_blocked` (terminal); legacy `blocked` reports map to `returned_blocked`, existing overdue-matching preserved exactly.

## 9. Registry snapshots v2 + metric-sample split

**Keyframes keep:** identity, declared topology (incl. optional groups), resolved configuration, equipment, permission posture, versioned hashes, vault binding, software versions. **Presence/health events take:** CPU/load, disk, thermal/under-voltage, boot/session state, vault ahead/behind freshness, RC state, pane activity, heartbeats. (Volatile data inside keyframes would invalidate the tens-of-rows/week envelope.)

**Walked columns (2026-08-22)** — `registry_snapshots` = envelope + `entity_type` (closed 6-enum) · `entity_uid` · `entity_alias` (name-as-it-was — tiny volume, human-listed; the cost argument that excluded aliases from metric_samples does not apply) · `tombstone: bool` (the ONLY stored operation — and the first-row-in-partition derivation is honestly named **`first_observed`**, not "created": a clean-epoch import or late-arriving entity is first-OBSERVED then, which need not be its creation (round-2 F11); `payload`/`payload_hash` are null iff tombstone) · `payload` (canonical JSON) · `payload_hash` (the write gate) · `cause` (generate|probe|equip|migration — the emitter's context, underivable) · `scan_id` · `vault_rev?` (null on probe rows). Declaration rows = events kind=`declaration`: the subject requires the kind+uid PAIR with `subject_kind` ∈ `vault|host` (`subject_alias` optional — round-8: this line said vault-only, contradicting §9d/manifest/DDL), with event tokens **`revision_seen`** (`detail={vault_rev}`) and **`scan_completed`** (`detail={scan_id, scope, counts, complete, source_rev}`) — v2.1; `event` is REQUIRED on this kind (two tokens, CHECK-enforced) — provenance joins run json_extract, acceptable at tens of rows/week. **Bot keyframes key on `bot_instance_uid`** (entity_type=`bot` → entity_uid is the INSTANCE — keyframes are per-host resolved state, and the SCD partition already includes host_uid; the logical actor's history is reachable through the instance's payload).

- SCD2 view: `PARTITION BY host_uid, entity_type, entity_uid ORDER BY occurred_at, ingest_seq` (**occurred_at, not observed_at** — first-hand snapshots carry null observed_at per §4; the earlier observed_at ordering was a consistency casualty of that ruling) — never bare `ts`; no dependence on timestamp uniqueness; indexes match the view.
- **Tombstones + scan completeness (v2.1, round-2 F11):** deletion is the only underivable operation, so only deletion gets a marker (`tombstone`). The emitter-owned rule survives but gains its missing FACT: every scan ends with a **`scan_completed` declaration event** (`events` kind=`declaration`, event=`scan_completed`, `detail: {scan_id, scope, counts, complete, source_rev}` — **scan_id REQUIRED**, round-3 F11: without it a completion cannot be joined to the tombstones it validates) — without it, complete-with-no-changes was indistinguishable from crashed-before-enumerating. Tombstones are valid only when a `scan_completed` with the SAME `scan_id` and `complete=true` exists (the join is by scan_id, never by time); self-healing still holds for SNAPSHOTS (the next run's hash gate catches up) — the completion event is what makes it hold for ABSENCE. `scan_id` groups one scan's rows.
- **Provenance without hash-suppression:** `declaration_observed` events record every newly observed vault revision even when resolved state is byte-identical — the provenance chain never disappears into the hash gate.
- **Canonicalization is a versioned spec** (encoding, Unicode normalization, numeric representation, null/default inclusion, path normalization, key ordering, serializer version, hash algorithm) with golden fixtures across supported versions. ("Sorted keys" vs "Pydantic field order" was a v1 contradiction; one canonical-bytes definition replaces both.)
- Human surface remains the field-level diff view; payloads bounded (verbatim short lists; hashes for bodies).

## 9b. Final data model — entity payloads and remaining families (finalized 2026-08-20)

This section supersedes the "v1 §10 normative for fields" pointer: the payloads below ARE the final field lists. Fields marked ⚑ carry privacy classification `sensitive` (§11: alias-first rendering, reveal is an explicit act, alias-only exports).

### HostPayload (keyframe; volatile → metric_samples per F12/F20)

```yaml
host_uid: str            # minted (F10); aliases: hostname, magicdns, operator_label?
aliases: {hostname: str, magicdns: str?, operator_label: str?}
os: linux|darwin;  arch: str;  kernel: str
ram_total_mb: int;  disk_total_gb: int          # stable hardware facts only
system:                                          # the claudlobby install (F14)
  claudlobby_version: str                        # git rev/tag
  claude_version: str;  node_version: str?;  python_version: str
  host_jobs: [{name: str, enrolled: bool}]
  plugins: [{name: str, version: str}]   # daily plugin update = estate-wide behavior change; record when
  emitters: [{name: str, armed: bool}]           # dormant-switch registry
  defaults_tier_hash: str                        # canonical hash of system.yaml defaults
declared_fleets: [str]   # fleet aliases from manifests — NEVER process inference
schema_version: str
# OUT to metric_samples: load, mem_available, disk_free, thermal/undervoltage flags,
# boot_time, tailscale up/ip.
```

### VaultPayload (keyframe)

```yaml
vault_uid: str;  alias: str                      # e.g. "example-claudron-vault"
role: primary|mounted                            # exactly one primary per host (F13)
mount_path: str
remote: str ⚑                                    # raw stored; rendered aliased
compat: {floor: str, cli_version: str?, ok: bool}   # claudron_compat
carries_fleets: bool
gitignore_safe: bool                             # doctor rung: runtime/ledger/.env covered
schema_version: str
# OUT to metric_samples: behind/ahead/last_fetch freshness (a failed fetch must
# never render as "up to date" — sample status carries fetch_failed).
```

### FleetPayload (keyframe)

```yaml
fleet_uid: str;  alias: str;  service_prefix: str
mission: str?                                    # the one-paragraph anchor, verbatim
mission_file: {path: str, content_hash: str}?    # charter drift via daily probe hash
manager: str | [str]                             # bot alias(es) — F5 scalar
groups:                                          # OPTIONAL logical layer (F5) —
  - {name: str, manager: str, members: [str], mission: str?}   # UI hides when len==1
org_edges: [{bot: str, reports_to: str?}]        # + manages edges, verbatim
roster: [str]                                    # every bot alias
defaults_summary:
  model: str;  effort: str?;  account: str
  list_tier_hashes: {skills: str, mcp: str, guardrails: str, protocols: str,
                     expertise: str, permissions: str, hooks: str}   # bounded
env_keys: [str] ⚑                                # names ONLY, never values
jobs: [{name: str, enrolled: bool}]
plugins_additional: [str]
vault_binding: {vault_uid: str?, path: str}      # resolved claudron_vault_path
telegram: {group_alias: str}? ⚑                  # raw chat id sensitive-separate
declared_hash: str;  vault_rev: str?;  schema_version: str
```

### ProjectPayload (keyframe — the third config tier, declared in projects.yaml)

```yaml
project_uid: str;  key: str                      # kebab slug = the PROJECT_TIER_<SLUG> env identity
fleet_uid: str                                   # the DECLARING fleet — grain is (fleet, key);
                                                 # same-key/different-tier across fleets is FLAGGED, never resolved
title: str;  repos: [str]                        # owner/name — "the join key mapping work to this project"
tier: auto|review|preview|human                  # governance: tier changes are the SCD2 payoff
validation_hash: str                             # bounded canonical hash of the validation block
mission_file: {path: str, content_hash: str}?    # same charter-drift pattern as fleets
declared_hash: str;  vault_rev: str?;  schema_version: str
# No projects.yaml = legitimately zero projects (empty state, not error).
# work_items.project_key stays a STRING at ingest; the reg_projects join
# happens at derivation — undeclared key = warn + trust metric, never reject.
```

### LibraryItemPayload (keyframe — what bots are made of)

```yaml
library_item_uid: str
category: str                # expertise|skills|mcp|guardrails|protocols|tools|voices|...
name: str;  source_tier: shared|fleet-overlay
fleet_uid: str?              # set for overlay items — the declaring fleet
content_hash: str            # canonical hash of the item's file(s)
title: str?;  description: str?   # frontmatter, bounded
declared_hash: str;  vault_rev: str?;  schema_version: str
# WHY an entity: skills reach bots via SYMLINK + live reload (reload-fleet,
# daily) — content changes under every equipped bot with NO generate, NO
# composed-hash change. Snapshotted at generate AND by the daily probe,
# closing the equipment×behavior loop at item-content grain.
```

### BotPayload (keyframe)

```yaml
actor_uid: str            # the logical specialist (survives restarts/moves)
bot_instance_uid: str     # THIS supervised install on THIS host
alias: str                # "bot:<fleet>/<name>" — what doors stamp, humans read
display_name: str?;  fleet_uid: str
account: str;  service: str          # BOT_SERVICE unit/socket name
model: str;  effort: str?
org: {mission: str?, reports_to: str?, manages: [str], group: str?, scope_hash: str?}
equipment:                # verbatim short lists; each id links into the library
  expertise: [str];  voice: str?;  skills: [str];  mcp: [str]
  integrations: [str];  guardrails: [str];  protocols: [str]
  resources: [str];  lessons: [str];  principles: [str]
  post_actions: [str];  tools: [str];  plugins: [str]
posture: ⚑                # the security surface — sensitive as a block
  permissions_mode: acceptEdits|dangerously_skip   # dangerously_skip badged loud,
                                                    # severity=high + remediation text
  tool_allow: [str];  tool_deny: [str]
  sandbox: {enabled: bool?, auto_allow_bash: bool?, config_hash: str}
  permissions_grants: {count: int, hash: str}
  hooks: [{event: str, matcher: str?, cmd_hash: str}]
  env_keys: [str]                                   # names only
  rc_enabled: bool
  telegram: {chat_alias: str?, require_mention: bool}
  git_credentials_profile: str?
schedule: {briefings: [str], sprint: str?}
vault_binding: {vault_uid: str?, path: str}?     # bot-tier override else fleet
composed_hashes: {claude_md: str, bot_conf: str, mcp_json: str, settings_local: str}
declared_hash: str;  vault_rev: str?;  schema_version: str
# OUT to metric_samples: session up, bridge up, RC live, pane activity, RSS.
```

### MetricSample (F20 — the volume lane; table `metric_samples`, walked 2026-08-20)

*(Renamed from `presence_health_events`: rows are neither presence nor events — they are **samples of levels**. "Presence" now names the Lane C LIVE derivation — is-it-up-right-now, in-memory, poller-fed, never a table — and "events" stays reserved for detections per the system_events reading rule.)*

```yaml
# envelope +
subject_kind: host|vault|fleet|actor|bot_instance|session   # shared vocabulary with system_events
subject_uid: str          # NO subject_alias — deliberate asymmetry vs
                          # communications/system_events: volume lane, rows are
                          # aggregated into charts and never read singly; display
                          # joins the registry once, not per row
metric: str               # registry-governed (METRIC_NAMES seed carries
                          # {name, unit, description} — unit lives in the
                          # registry, never on rows)
value: json               # number | bool | string | object (load triplet); hot
                          # numeric metrics promote to indexed generated columns
                          # on evidence
status: ok|warn|alert|null  # THE EMITTER'S JUDGMENT, recorded as a claim with
                          # attribution — thresholds live in per-emitter,
                          # fleet-overridable config, so the registry CANNOT
                          # honestly own this mapping (contrast
                          # system_events.severity, which it can); null = plain
                          # sample, no judgment made
```

Emitters (all existing machinery, pointed at emit): bot-vitals, keepalive heartbeats, fleet-memory-check, host-health-check, disk-monitor, the vault-freshness probe, creds-check. Seed metric registry: `host.load` `host.mem_available_mb` `host.disk_free_gb` `host.thermal_flags` `host.undervoltage` `host.boot_time` · `vault.behind` `vault.ahead` `vault.last_fetch_age_s` `vault.fetch_failed` · `bot.session_up` `bot.bridge_up` `bot.rc_ok` `bot.pane_last_change_age_s` `bot.heartbeat` `bot.rss_mb` · `host.job_ran` (one sample per machinery run via the shared lib-common emit hook — EVERY run leaves a trace; stale-emitter detection = expected job_ran absent; runs are LEVELS here, detections stay system_events) · `env.key_state` (emitted by creds-check runs: `{tier, key, state: present|empty|absent}` — names never values; the #1213 present-but-empty class as observation).

Sizing: ~21 bots + host at roughly per-minute cadence ≈ 30–45k rows/day ≈ a few MB/day — SQLite-trivial with the `(subject_uid, metric, ingest_seq)` index. **Retention ruled (2026-08-20): raw samples 30 days — the incident-join window; NO rollup family in v1.** Invariant correction (supersedes the earlier "rollups are Lane C and survive" line, which was self-contradictory): a rollup that outlives its aged-out raws is not rebuildable and would silently become authoritative — so if long-horizon trends ever earn persistence, rollups enter as a **Lane B fact family through emit**, never as a Lane C view. Within the 30-day window, latest-per-metric and windowed aggregates remain ordinary Lane C derivations.

### SystemEvent (F19) — walked 2026-08-20 under earns-its-place

*(Physical home: `events` kind=`system`; the `type` token below is stored in the stream's `event` column.)*

*(Renamed from `lifecycle_events` during the walk: the emitters are the `system:<job>` actors — table name and actor grammar now agree — and "lifecycle" is freed to mean only task/message lifecycles, dissolving the F8 "lifecycle timeline" collision.)*

```yaml
# envelope +                (emitting script IS the envelope's `emitter` —
#                            the old `source` column was redundant and is KILLED;
#                            legacy import maps JSONL source -> emitter)
subject_kind: host|vault|fleet|actor|bot_instance|session|null
subject_uid: str?;  subject_alias: str?    # ANCHOR-PAIR semantics (round-6):
                                           # kind+uid are nullable TOGETHER —
                                           # both set or both null; alias is
                                           # legal only WITH the pair. Host
                                           # events (under-voltage, disk) name
                                           # the host, not a bot — the kind
                                           # field is what makes that
                                           # expressible
type: str                 # registry-governed (F19): seeded from events.py
                          # CRITICAL_TYPES + the Phase-2b emitter inventory;
                          # unknown types INGEST + trust-counter + doctor listing
severity: critical|notice|null    # REGISTRY-OWNED, point-in-time: ingest stamps it
                          # from the package-owned seed module (plane/registries.py);
                          # callers cannot set it; unknown type => null
data: json                # bounded diagnostic payload (existing events' data{}
                          # verbatim); over-cap => data_truncated flag ONLY — the
                          # communications sha-proof triple is deliberately NOT earned here:
                          # communications bodies are the record of what was said, system-event
                          # data is pointer-grade diagnostics whose full text lives
                          # in the emitting script's own logs
data_truncated: bool
```

Reading rules (all three load-bearing): **events are DETECTIONS, never states** (overdue_dispatch here records "the watchdog fired at T"; live overdue-ness is only the task derivation's flag; session_missing = detection => lifecycle, session-up = level => presence). **Repeated detections are repeated rows** — debounce is the emitter's policy (fleet-pulse's existing debounce preserved), grouping is the derivation's job; a dedup column would smuggle state into a fact table. **Pairing is derivation** — bridge_down→bridge_heal matches by subject + type-family over time; a resolved_by column would let one row claim knowledge of a later row. Cross-table demo of `causation_id`: a FLEET ALERT is TWO rows — the lifecycle detection + the alert-class communications intent whose `causation_id` = the detection's `event_id` — so "why did this alert exist" is a click-through, not a grep.

### WorkstreamContract + WorkstreamEvent (F6, F21) — walked 2026-08-22

```yaml
workstream_contract:      # PHYSICAL: the `workstreams` construct table (envelope +).
                          # Storage is uid-only (owner_uid, opened_by_uid) — aliases
                          # resolved at ingest, rendered via registry join (§9d rule).
                          # The contract row IS "opened" (F21)
  workstream_id: str      # existing id scheme preserved, deliberately pattern-free
                          # (the single-writer mints; format is foreign vocabulary,
                          # same stance as project_key)
  title: str;  goal: str?
  owner: str?             # alias -> actor_uid; unowned workstreams exist
  opened_by: str          # alias -> actor_uid
  project_key: str?       # kickoff-declared association ("this campaign is for
                          # acme-shop") — a kickoff-time fact, which is what an
                          # immutable row is FOR; nullable so cross-project
                          # campaigns stay expressible. The work-item derivation
                          # survives as the observed complement; declared-vs-
                          # observed mismatch is a flag (org-overlay pattern).
                          # Concedes the earlier derivation-only ruling, which
                          # failed exactly when wanted most: a fresh campaign has
                          # no work items, and tagging is optional
  # Observed project coverage still derives via member work items'
  # repo/project_key — spanning campaigns need no special case.
  # No mission link (fleet_uid reaches it in one hop) · no repo/project
  # (campaigns span repos; coverage derives from member work items) · no
  # initial horizon (staleness = age-since-last-event vs fleet-policy window,
  # overridden by latest renewed_until — a stored deadline would duplicate it)

workstream_event:         # PHYSICAL: `events` kind=`workstream` (envelope +)
  workstream_id: str
  event: progressed|renewed|blocked|unblocked|closed|archived|plan_linked|plan_unlinked
  # detail additions (v2.1, F21): next_step? on progressed/renewed (the door's --next);
  # disposition (done|abandoned) REQUIRED in detail on closed (the door's close --status).
  # OPEN-TIME --next (round-3 F10): the open door emits contract + an
  # accompanying `progressed` event carrying next_step IN THE SAME atomic
  # batch — the contract stays immutable, nothing is unrepresentable
  actor: str?             # alias -> actor_uid
  plan_ref: str?          # meaningful on plan_linked/plan_unlinked: an AUTHORED
                          # plan artifact (repo-doc path or issue URL), pattern-free
                          # foreign vocabulary. SET SEMANTICS (settled 2026-08-22 on
                          # operator usage: epics carry ~10 live planning docs at
                          # once): plan_linked adds to the campaign's plan set,
                          # plan_unlinked removes; current set = linked - unlinked,
                          # plural whenever reality is. Supersession is the pair
                          # unlink(v1)+link(v2) — no special case. No role/anchor
                          # column: which doc is spec vs phase plan is the docs'
                          # own business (the epic links its phases); `note` labels
                          # a link when wanted. The plane lists, never ranks.
                          # Kickoff door emits contract + first plan_linked.
                          # Chain: plans -> workstream -> project (transitively
                          # attached, no plans table, no frozen columns)
  note: str?              # authored, small cap, REJECTS over-cap; carries the
                          # blocked reason and free prose — disposition is its
                          # OWN required detail field on closed (round-4 F10
                          # cleared this stale line); the old blocked_reason
                          # column stays KILLED as pure duplication
  renewed_until: ts?      # meaningful on renewed
  # No session_uid — workstreams are not session-bound, no orphan class
  # (contrast task_events, where it earned its place for orphan tracking)
```

Vocabulary notes (deliberate, not drift): **no blocked split** — F17's waiting/returned distinction exists because a task has an assignee to hand responsibility back to; a campaign has no such party. **`unblocked` is an expansion** — today's verbs have block and no unblock; the shim maps nothing to it until the door gains the verb. **`plan_linked`/`plan_unlinked` are likewise expansions** (unlink exists because a typo'd ref must be correctable append-only). **Plan STATUS is never stored**: its SSOT is the doc itself (phase markers + archive convention, already consumed by implement-plan/session-resume); the observed lane structurally cannot hold it (status change = UPDATE or a foreign event family); campaign motion is answered by the plane's OWN events. Plan-status-in-UI, if ever wanted, is a render-time read of the anchor doc — displayed live, stored never. Doc-side `workstream:` frontmatter is the doc ecosystem's complementary convention (clauDNA/index territory); the plane's authoritative graph is the event trail, and a frontmatter mismatch is a discoverable inconsistency, not something the plane resolves. **`closed` carries the door's mechanical disposition (`done|abandoned`) in detail — which is NOT an outcome enum** (round-3 F10 resolved the apparent contradiction): disposition records how the door closed it; goal-achievement OUTCOME is Phase 5's outcome-labelled-learning seam, and `note` carries prose until a structured `outcome` field earns ratification there.

Verb mapping 1:1 (`open`→contract · `progress`→`progressed` · `renew`→`renewed` · `block`→`blocked` · `close`→`closed` · `prune`→`archived`). Status (`active|stale|blocked|closed|archived`) is always derived — contract × events × clock × policy window, never stored. **Transition mechanics:** the `workstream-update.sh` shim writes the db through emit AND regenerates `workstreams.json` as a Lane C projection, so `brief.py`, the fleet-pulse stall checks, and sprint selection keep reading the file unchanged until each is repointed; the file's authority ends when the shim lands, its existence when its last reader moves.

### SessionDigest / SessionUsage (adopted as-is, usage pilot-pending)

**[2026-10-04 amendment, #2145 P1]** `session_usage`/`utilization_windows`: decided on #2145 P2's evidence.

```yaml
session_digest:           # envelope + — transcript-digest.sh's existing rubric verbatim
  session_uid: str;  actor_uid: str
  status: ok|skipped
  context: str?;  worked: str?;  failed: str?;  would_change: str?;  reusable: str?

session_usage:            # envelope + — transcript-usage.py's existing axes verbatim
  session_uid: str;  actor_uid: str
  tokens: {input: int, output: int, cache_read: int, cache_write: int}
  protocol_sensitive: int;  cost_weighted_total: int
  comms_share_est: int?
# utilization_windows: {bot_instance_uid, window_start, window_end, busy_pct}
# USAGE LANE IS PILOT-PENDING (Phase 3): if native OTel metrics answer the
# mapping/duplicate/gap questions, the transcript parser retires and this
# family is fed by the OTel adapter — the MODEL stays, the source changes.
```

### Lane C — final derived set (closes the walk)

`reg_hosts / reg_vaults / reg_fleets / reg_bots / reg_projects / reg_library_items` (current-state, hash-verified, disposable) · SCD2 `*_history` views (F16 windowing over snapshots) · `registry_changes` field-level diff view · `task_status` view (evidence-based activation, §8) · `workstream_status` view + `workstreams.json` compatibility projection (transitional, F6) · presence (live, in-memory — pollers + latest samples) · in-window sample aggregates (never outliving raws) · trust metrics (emit/committed/spooled/rejected · duplicate ids · oldest spool age · replay failures · dual-write mismatches · raw-by-caller · unacked-delivery age · projection lag · system-event-unknown-type count · provisional-actor count) · interaction-density graph (never "observed org") · FTS index (permitted content only, completeness-stated).

### Vocabulary governance census (2026-08-20 walk)

Three mechanisms, counted: **12 closed vocabularies** — code-governed enums (Pydantic `Literal` + DDL `CHECK`, pinned by the parity test): message_class · command_type · transmission state · carrier · task event · workstream event · stream kind · privacy level · snapshot cause · entity type · identity kind · subject kind (shared: metric_samples + system_events) · sample status; changing one = code + migration, on purpose. **2 open registries** — system-event types (with severity) and metric names, both seeded from ONE package-owned module (`plane/registries.py` — which ships in Phase 1 carrying FIELD_POLICY, the field-classification/cap ENFORCEMENT registry, so caps live once), warn-on-unknown at ingest, additions by PR; **no vocabulary registry tables in v1** — a table plus its management door arrive together with #903 if runtime mutation is ever needed (a table without its door is a constant with a sync-bug surface). QoL surfaces for the seed, in order of cheapness: `claudlobby plane registry` prints it; the `plane schema` export carries it to the UI; and if ad-hoc SQL wants it joinable, a **Lane C projection** synced from the seed at plane start (rebuildable, never written by anything else) is the census-compatible "printed to a table" form. **1 identity table** — `identity_registry` is not a vocabulary: runtime-minted alias→uid mappings, never seeded. Lane A vocabularies (project tier, fleet.yaml fields) keep their existing `known_values.py` + validator governance; the plane adds nothing there.

**With this section, every model in the system is finalized.** Remaining open items are implementation-owned only (§19: canonical-bytes golden fixtures, ingest benchmark, DDL mechanics, Claudron#145 answers).

**PRECEDENCE RULE (2026-08-23, ends the summary-drift class):** where any prose summary in this document disagrees with `KIND_MANIFEST`, the migration DDL, or §9d's column reference, **those three govern** — summaries are informative, and a drifted summary is an editorial defect, never a semantics change.

## 9d. Column-level reference — the complete physical model (top-down review 2026-08-24)

The authoritative physical inventory: **9 tables + the spool directory in the v1 kernel+2b phases; 11 once the session tables land** (v2.1 count correction). Everything below was cross-checked against the Phase-1 plan's DDL in the same pass; defects found are listed at the end.

### Cross-cutting rules (each stated once, here)

- **The physical envelope is 17 columns on every Lane-B table** (v2.1: + `origin` NOT NULL default 'live' · `import_batch` NULL · `confidence` NULL — F18 representability): `ingest_seq` (NOT NULL UNIQUE — the ONLY enforced foreign key, → ingest_ledger) · `event_id` (NOT NULL UNIQUE) · `schema_version` (NOT NULL) · `occurred_at` (NOT NULL) · `observed_at` (NULL — first-handedness assertion, §4) · `ingested_at` (NOT NULL) · `host_uid` (NOT NULL) · `fleet_uid` (NULL — host-scoped rows have none; Pydantic REQUIRES it for communication/work_item/assignment/workstream and kinds transmission/task/workstream) · `emitter` (NOT NULL) · `source_ref` (NULL) · `correlation_id` (NULL) · `causation_id` (NULL) · `trace_id`/`span_id` (NULL).
- **Requiredness split**: DDL CHECKs guard *vocabularies* and kind-scoped NOT-NULL refs (the events CHECK); *per-family requiredness beyond that* (e.g. fleet_uid on workstreams) is Pydantic-enforced — one place per rule, never duplicated approximately.
- **Alias denormalization rule**: aliases are stored ONLY where rows are read singly by humans — `communications.sender_alias/recipient_alias`, `events.subject_alias`, `registry_snapshots.entity_alias`. Every other reference is uid-only, rendered via `identity_registry` join. (This is why assignments/workstreams carry no alias columns.)
- **Soft references everywhere**: no domain FK is enforced (only `ingest_seq`→ledger). Deliberate: append-only tables reference across time, legacy import lands rows whose targets never existed, and a missing target is a *finding* (trust metric), never a write failure.
- **The complete mutation surface** — everything else is INSERT-only forever: `identity_registry.last_seen/provisional` **and `alias` on rename (v2.1: rename is a sanctioned UPDATE — the CURRENT name lives in the registry; name-as-it-was history lives on rows' denormalized aliases and snapshots, so no alias-history table exists)** · spool files' `attempts` counter (mutable until deleted-after-ingest) · **retention DELETE, family-scoped and policy-driven** (metric_samples 30d in v1; other windows per §11 at cutover — deletion for retention is not mutation of history, and no other DELETE exists). **Ledger rows are NEVER deleted** (v2.1): the 4-column ledger is the ordering authority and the event_id dedupe horizon — retention deletes family rows only, so the dedupe window is the ledger's lifetime (indefinite in v1, revisited with §11 windows at cutover) · Lane C rebuilds (disposable by definition).
- **Wire naming rule**: the emit `event_type` selects the Pydantic model, which maps to (table, kind). Construct types: `communication, work_item, assignment, workstream, registry_snapshot, metric_sample, session_digest, session_usage`. Stream types: `transmission, task, system, declaration` — and **`workstream_event`** for kind=workstream, the ONE suffixed name, forced by the collision with the construct type (documented asymmetry, not drift). `ingest_ledger.family` stores the wire type.

### Table-by-table (family columns; envelope omitted)

**`communications`** — 21 (envelope-fleet ruling, §6b #4/PR-B: the envelope `fleet` is the SENDER's fleet; a cross-fleet recipient's fleet rides the `recipient_alias` — `bot:<fleet>/<session>` — resolved by the door's peer resolver, never inferred from the envelope): `msg_id` TEXT **PK** · `sender_uid` NOT NULL · `sender_alias` NOT NULL · `sender_session_uid` NULL · `recipient_uid`/`recipient_alias` NULL (null ONLY when genuinely unresolvable — trust-counted; never for tmux sends) · `recipient_raw` NULL ⚑ · `message_class` NOT NULL CHECK(12) · `command_type` NULL CHECK(5) · `work_item_id` NULL · `assignment_id` NULL · `workstream_id` NULL · `deliberation_id` NULL (Phase-5 seam) · `reply_to_msg_id` NULL (self-ref) · `supersedes_msg_id` NULL (self-ref) · `body` NULL (per privacy) · `body_bytes` NOT NULL df 0 · `body_sha256` NULL · `truncated` NOT NULL df 0 · `privacy` NOT NULL CHECK(3) · `idempotency_key` NULL.

**`work_items`** — 7: `work_item_id` NOT NULL UNIQUE · `title` NOT NULL · `created_by_uid` NOT NULL · `workstream_id` NULL · `repo` NULL · `project_key` NULL · `body` NULL (authored — over-cap REJECTS).

**`assignments`** — 6: `assignment_id` NOT NULL UNIQUE · `work_item_id` NOT NULL · `assignee_uid` NOT NULL · `assigned_by_uid` NOT NULL · `expected_by` NULL · `dispatch_msg_id` NULL **with a UNIQUE partial index WHERE NOT NULL (v2.1: the dispatch pair's 1:1 is now ENFORCED on this side; a communication may be referenced by at most one assignment)**.

**`workstreams`** — 6: `workstream_id` NOT NULL UNIQUE (foreign scheme, pattern-free) · `title` NOT NULL · `goal` NULL · `owner_uid` NULL · `opened_by_uid` NOT NULL · `project_key` NULL.

**`events`** — 20 (v2.1): `kind` NOT NULL CHECK(5) · `event` NOT NULL-per-kind (every kind now requires its token; per-kind vocabulary CHECK, NULL-safe require-AND-forbid form — F3) · `carrier` (transmission-required, others forbidden) · **promoted (F7): `attempt_no` (transmission-required) · `carrier_ref` (transmission-only, indexed — Telegram reconciliation/dedupe) · `deadline` (task-only) · `successor_id` (task-only) · `renewed_until` (workstream-only)** · `msg_id` (transmission-required) · `work_item_id` (task-required) · `assignment_id` (task-only) · `workstream_id` (workstream-required) · subject triple (system: ANCHOR-PAIR — kind+uid together or both null, alias only with the pair; declaration: kind+uid REQUIRED with kind ∈ vault|host, alias optional) · `actor_uid` · `session_uid` · `severity` (system-only, registry-stamped) · `detail` (per-kind JSON tail: transmission = destination ⚑/error/part_no/part_count; task = progress/summary/pr_url; workstream = note/next_step/disposition/plan_ref; system = data{}; declaration per token — revision_seen={vault_rev}, scan_completed={scan_id, scope, counts, complete, source_rev}) · `detail_truncated`. The kind manifest (contracts.KIND_MANIFEST) is the SSOT for required/forbidden/vocabulary per kind — contracts, DDL CHECK and the INSERT-matrix test all derive from it.

**`registry_snapshots`** — 9: `entity_type` NOT NULL CHECK(6) · `entity_uid` NOT NULL (**bot → bot_instance_uid**) · `entity_alias` NOT NULL · `tombstone` NOT NULL df 0 · `payload` NULL (null iff tombstone) · `payload_hash` NULL (ditto) · `cause` NOT NULL CHECK(4) · `scan_id` NOT NULL · `vault_rev` NULL (null on probe rows).

**`metric_samples`** — 5: `subject_kind` NOT NULL CHECK(6) · `subject_uid` NOT NULL · `metric` NOT NULL (registry, warn-on-unknown) · `value` NOT NULL (JSON) · `status` NULL CHECK(3) (the emitter's claim).

**`identity_registry`** (registry, not observed lane) — 7: `uid` TEXT **PK** · `kind` NOT NULL CHECK(8) · `alias` NOT NULL, UNIQUE(kind, alias) · `parent_uid` NULL (self-ref: actor→fleet) · `provisional` NOT NULL df 1 · `first_seen`/`last_seen` NOT NULL.

**`ingest_ledger`** — 4: `ingest_seq` INTEGER **PK AUTOINCREMENT** · `event_id` NOT NULL UNIQUE · `family` NOT NULL (the wire type) · `ingested_at` NOT NULL.

**`session_digests` / `session_usage`** (migration 0002+) — envelope + `session_uid` NOT NULL · `actor_uid` NOT NULL · digest: `status` CHECK(ok|skipped) + five NULL text fields; usage: four token INTs NOT NULL + two axis INTs NOT NULL + `comms_share_est` NULL. 0..N usage rows per session (re-runs); latest-wins is a derivation.

**Spool** (files, not a table): `{event_id, spooled_at, error, attempts, request}` per file; quarantine/ + `.reason` sidecars.

### Relationship map (cardinalities; all soft refs)

| From | To | Cardinality | Via |
|---|---|---|---|
| any `*_uid` column | identity_registry | N : 0..1 (soft — a uid can predate/outlive its registry row; v2.1 correction) | uid |
| identity_registry.parent_uid | identity_registry | N : 0..1 | actor→fleet |
| events kind=transmission | communications | N : 1 | msg_id (a communication has 0..N transmissions) |
| communications.reply_to / supersedes | communications | N : 0..1 | self-refs, chains |
| communications | work_items / assignments / workstreams | N : 0..1 each | the decorator links |
| assignments | work_items | N : 1 | a work item has 0..N assignments (retry/reassign) |
| assignments.dispatch_msg_id ↔ communications.assignment_id | — | 0..1 : 0..1 | the dispatch pair — 1:1 when both set, written in one door call |
| events kind=task | work_items | N : 1 | + N : 0..1 to assignments |
| events kind=workstream | workstreams | N : 1 | plan set = derived from plan_linked − plan_unlinked |
| work_items | workstreams | N : 0..1 | ad-hoc tasks have none |
| work_items / workstreams | project | N : 0..1 | project_key STRING → reg_projects at derivation (warn, never reject) |
| registry_snapshots | (host, entity_type, entity_uid) | 0..N per partition | the SCD chain; consecutive rows = the diff view |
| events kind=`declaration` | vault or host only | N : 1 | kind+uid pair required, alias optional |
| `metric_samples` | any entity | N : 1 | subject kind+uid pair (no alias by design) |
| workstream plan set | plan docs (outside DB) | 0..N | plan_ref strings, never validated |
| session_digest / session_usage | session | 1 / 0..N : 1 | session_uid (derived minting, §3) |

### Canonical write orders (the door choreography)

- **Dispatch** (one door call, task module + communication + transport in fixed order): `work_items` → `assignments` → `communications` (dispatch pair set both ways) → events `transmission(send_attempted)` → `transmission(pane_submitted)` → on ack: **one row** — `transmission(recipient_acknowledged)` (v2.1/F9: the task-side echo is deleted; activation derives through assignment→communication→acked-transmission with terminal-state dominance, so a crash can no longer strand a received-but-inactive task between two rows).
- **Report**: `communications` (report-class) → `task(completed|failed|returned_blocked)` with `causation_id` = the report's `event_id`.
- **Alert**: events `system(<detection>)` → `communications` (alert-class) with `causation_id` = the detection's `event_id`.
- **Campaign kickoff**: `workstreams` → `workstream_event(plan_linked)` per anchor doc.
- **Registry scan**: 0..N `registry_snapshots` (hash-gated) + 0..N tombstones (only on complete enumeration) + `revision_seen` declarations per newly seen rev — and **every scan ends with the mandatory `scan_completed` declaration** (complete flag; tombstone validity joins on its `scan_id`) — one `scan_id` across all.

### Round-2 external review (2026-08-24) — implementation-blocking findings reconciled

F1 placeholder drift + nested-transaction early commit (INSERTs now built from column lists; ingest sole transaction owner) · F2 non-atomic migrations + host-uid race (scripts own BEGIN IMMEDIATE…COMMIT + version stamp; O_EXCL minting) · F3 NULL-CHECK acceptance (require-AND-forbid manifest-generated CHECK + executed INSERT matrix) · F4 envelope-less wire + no atomic dispatch (EmitRequest carries the envelope; emit-batch unit of work) · F5 dual-ack crash window (single ack, derived activation, monotone reducer) · F6 spool durability + taxonomy (fsync file+dir; occurred_at finalized pre-attempt; retryability by SQLite error class; downgrade never spooled) · F7 promoted columns + read benchmarks · F8 capture-policy enforcement + file modes (F23) · F9 threat model (F22) · F10 door-reality matrix (§13) + F18/F21 representability. All verified by executed probes; closure table in the session record.

### Defects found and fixed by this review

1. Three "né" strings self-referenced after the rename sweep (F16 row, §6 mapping) — restored to the real former names.
2. §8's task vocabulary still listed `contract_created` and bare `blocked` — both overruled (one-fact-one-row; F17); §8's blocked paragraph still called it an open §19 item — it is RULED.
3. §4 and §19 still called the physical form an open lock item / typed-per-family — both now cite F16-v2.
4. §7's transmission block still described the entity-era shape (`attempt_id`, destination-as-column) — and the review killed **`transmission_id` outright**: a log row's identity is its `event_id`; the trx id was a relic of when attempts were an entity table.
5. Declaration rows had no stated physical shape post-F16-v2 — now: subject pair names the vault/host, `event` REQUIRED (`revision_seen` | `scan_completed`), detail PER TOKEN: revision_seen={vault_rev}, scan_completed={scan_id, scope, counts, complete, source_rev}.
6. `entity_type=bot` snapshots never said WHICH uid — ruled: `bot_instance_uid`.
7. Session uids had no minting story — ruled: deterministic sha256 derivation, bash-computable, no registry row required.
8. The wire-type collision (workstream construct vs workstream event kind) was latent — ruled: `workstream_event` as the one suffixed wire name.
9. The mutation surface (retention DELETE, spool attempts, identity updates) was implicit across sections — now enumerated once.
10. Alias denormalization and soft-ref rules were scattered — now stated once with their reasons.

## 10. Spool contract

Mint `event_id` before any db access · serialize the full versioned envelope · atomic temp-write + rename · infrastructure failures separated from contract violations · replay under a unique `event_id` constraint (duplicate replay = success) · delete only after committed ingestion · capped retries · poison/unsupported-version quarantine (never retried forever, never silently discarded) · oldest-age + retry-history exposed · drains independently of the UI daemon. Operator verbs: `claudlobby plane spool list|inspect|retry|quarantine`, plus `plane status` / `plane doctor`.

## 11. Privacy & retention — pre-v1 requirements

Ratified **before** the first canary stores anything searchable (tailnet admission is network access control, not content authorization):

- **Field classification registry (v2.1 — the enforceable form):** every content-bearing field is classified in `plane/registries.py` and the policy is enforced at the door (F23). The table: `communications.body` CONTENT (policy-gated: dropped in metadata mode) · `communications.recipient_raw` SENSITIVE · transmission `detail.destination` SENSITIVE · `work_items.body` CONTENT · task `detail.summary` CONTENT · workstream `detail.note`/`next_step` CONTENT · system `detail.data` DIAGNOSTIC (bounded, policy-gated) · vault `remote`, fleet `telegram`, bot `posture` SENSITIVE (registry payloads) · everything else METADATA. Caps are BYTES. Spool entries store the policy-applied envelope, never a fuller body.
- Collection defaults per F7 (metadata + redacted preview; bodies opt-in per fleet — operator estate: on); **the mode comes from plane config keyed by fleet, never from the caller's request** (F23).
- **Storage hardening (v2.1):** 0700 directories, 0600 files — db, WAL, SHM, spool, quarantine, backups — set explicitly (sqlite3 creates 0644 by default, probe-confirmed); nightly `.backup` inherits the same modes and its access story ships with §11, not later.
- ANSI stripped at the door; native OTel content gates (`OTEL_LOG_USER_PROMPTS` etc.) **off by default**, enabling them is an explicit disclosed act; hosted export (LangSmith) is an explicit operator decision per fleet.
- Raw identifiers (chat ids, remotes) stored separately from alias-first presentation; exports alias-only; full-content reveal is an explicit UI act; FTS indexes only permitted content and search results state completeness when bodies are redacted/truncated.
- Local file permissions, backup handling, and deletion behavior specified with the schema; retention windows are part of this policy — the v1 "no retention until 1 GB" line is **removed**.
- Sensitive-by-nature registry fields (permission posture, env-key names) carry classification; `dangerously_skip` badging includes severity + remediation.

## 12. Build-vs-adopt (three layers; verified 2026-08-18)

1. **Execution runtime** — Claude Code sessions today. LangGraph / Deep Agents / CrewAI / Agent SDK are real candidates *someday* (they support persistence, long-running async subagents with follow-up/cancel — the "frameworks are ephemeral" and "frameworks can't consensus" claims are withdrawn). Adopting one changes who owns execution and forfeits the existing harness + subscription economics; they are futures behind the execution-adapter seam, not v1 choices.
2. **Telemetry/tracing** — adopt. Native OTel confirmed: `agent_id`/`parent_agent_id`, `workflow.run_id`/`workflow.name`, beta distributed tracing (`CLAUDE_CODE_ENHANCED_TELEMETRY_BETA`), `TRACEPARENT` propagated to Bash/PowerShell subprocesses and **accepted inbound by `-p`/Agent SDK — while interactive sessions deliberately ignore inbound trace context**. The precise limitation that defines the build boundary: a tmux-injected peer dispatch stays uncorrelated unless Claudlobby instruments the boundary. So: mint `msg_id`, attach `trace_id`/`span_id`/correlation/causation, emit producer/consumer semantics per OTel messaging semconv, export through OTel — **authoritative domain record stays local**. LangSmith's official Claude Code plugin (verified: messages/tools/compaction/subagents, `thread_id` grouping, `CC_LANGSMITH_METADATA`, no rewrite) is a pilot for intra-session tracing/eval. **[2026-10-04 amendment, #2145 P1]** The LangSmith plugin pilot is **superseded** (LangSmith is out of scope; telemetry stays local). The tmux-boundary `trace_id`/`span_id` instrumentation is **deferred**: interactive sessions ignore inbound trace context and Codex documents no propagation, so the dispatch join is the session uid (#2145 §2.2) and the envelope columns stay. **The OTel direction is inverted:** "export through OTel — authoritative domain record stays local" described the plane *emitting*; under #2145 OTel flows *into* the plane — the runtimes export, Claudlobby's normalization layer and intake consume (#2145 P2) — and the outbound half is **deferred, not superseded**: nothing reads an outbound stream today, and #2145 §11 keeps telemetry on the local box.
3. **Organizational domain model** — build. Nothing off the shelf knows actors, dispatch contracts, acknowledgement, topology, supervision, workstreams, or misroutes.

**Pilots (Phase 3, one canary bot, conservative content):** (a) native OTel → answers cumulative-vs-delta, duplicate/gap behavior on retries, collector cost on the Pi, session→actor mapping — decides whether `session_usage`/`utilization_windows` are deleted from the roadmap; (b) LangSmith plugin with safe metadata (`host_uid`, `fleet_uid`, `actor_uid`, `bot_instance_uid`) — decides which trace surfaces we never build. **[2026-10-04 amendment, #2145 P1]** Pilot (b) is superseded (item 2's note); pilot (a) is #2145 P2's native OTel, normalized into the plane.

## 13. Enforcement net & migration

- Doors become shims over `communication-send` (identical interfaces, canary-able per bot). `pane_send_verified` emits transport-attempt evidence when handed a `msg_id`; otherwise ledgers `raw_control` with caller provenance.
- **Door-reality matrix (v2.1, round-2 F10 — measured against current lib/, not assumed):** `dispatch-task.sh` writes its ledger BEFORE sending (and legitimate non-task/freeform sends are ID-LESS) · `report-back.sh` SENDS FIRST and ledgers after (`bot_tmux_send` :152 → the `_emit_ledger_event` CALL at :184; :157 is the function declaration) · `pane_send_verified` accepts no msg_id today and returns success on several acknowledged-ambiguous branches · alerts fan ONE semantic signal into tmux AND Telegram independently (two transmissions, one causation parent) · the installed Telegram bridge chunks one message into MULTIPLE API sends that can partially fail (modeled as per-part transmissions, §7) · `workstream-update.sh` carries `--next` and `done|abandoned` (now in F21). **Phase-0 inventory: COMPLETE** (`documentation/plans/2026-08-25-phase0-door-inventory.md`, rebuilt 2026-08-23 against origin/main @ `e9311da` after the round-4 version was caught reusing stale-checkout facts — notably tg-post's exit semantics, changed upstream in `bd4c0aa`) — per-door matrix covering ID minting/sink/order/returns/retry/legacy readers; the five disproof targets carry evidence state (ID-less paths real and representable; ambiguous-success branches → `unknown`; fanout → per-carrier transmissions; write-order inversions confirmed both directions with the report-back crash-exposure change flagged for explicit canary; next/disposition closed at the model). Residual enumeration (exact ambiguous branches, harness-exemption mechanics) is Phase-2 shim-design work, named in the inventory doc. The bridge is EXTERNAL (plugin-versioned): its emitter ships as an adapter with a declared bridge-version floor, re-validated on plugin update.
- **Raw rate is tracked by caller class** (dispatch/report vs keepalive/pulse/briefing/sweep control-plane) — control traffic is classified, not zeroed; a global zero was the wrong target. Phase 0 re-inventories every callsite against current main.
- **Dual-write canary:** one durable id minted before either sink; the sink that determines command success is declared; per-sink results recorded; reconciliation by id; mismatches exposed — never inferred equivalence from timestamps+text.
- **Backfill:** compare a clean semantic epoch (old ledgers as read-only legacy history; import only where provenance is adequate) against broad first-boot backfill — deterministic import ids (file identity + offset + content hash), `source=legacy`, batch + confidence, malformed records preserved as gaps, restartable/idempotent, dry-run counts, **never silently infer task closure**. Decision falls to the implementation plan with a stated default: clean epoch + selective import.

## 14. Performance & dependency gates

Before locking implementation: cold/warm emit p50/p95 on the Pi · 20–25-bot burst · concurrent system-event + communications writers · **READ benchmarks (v2.1/round-3 F7): the four derivation queries (attention, task-status, workstream-status, submitted-not-acked reconciliation) over realistically seeded mixed history with `EXPLAIN QUERY PLAN` recorded — measurable budgets: each query p50 ≤ 50 ms at the 400-item/20-bot seed on the Pi AND no un-indexed full scan of `events`; breach either and a DEFECT INVESTIGATION opens (§19.8 — the former automatic F16-v2 flip is retired; a schema change proposed on performance grounds must independently justify itself as domain-correct)** · `busy_timeout`, transaction mode, retry budget, WAL checkpoint policy, `synchronous` mode specified · disk-full behavior · startup/import time. Dependency/capability matrix for FastAPI/Pydantic/ttyd/Tailscale/frontend: optional UI features degrade without disabling the core ledger. Thumbnail capture: one bounded backend sampler per pane, cached — never multiplied by browser count.

## 15. Schema compatibility, testing, trust metrics

- Shell doors are the highest-risk clients: accepted schema versions (N/N-1), unsupported-future behavior, stable JSON input, exit codes, fixtures, downgrade refusal, pre-migration backup + restore verification. TS-type regeneration CI-verified.
- **Parity is EXECUTED, never regexed (v2.1, round-2 F3):** vocabulary/requiredness parity between contracts and DDL is proven by an accepted/rejected INSERT matrix generated from `KIND_MANIFEST` and run against the INSTALLED schema (`sqlite_master`/`table_info`), plus per-kind forbidden-column probes. Regexing the migration source is banned — it passed while the CHECK accepted invalid rows (probe-confirmed).
- **Test matrix (pre-substrate, not post-UX):** empty-db migration · migration from every released schema (obligation begins at cutover — pre-cutover schemas are never "released") · downgrade refusal · append-only enforcement · envelope constraints · duplicate `event_id` replay · concurrent emitters · timestamp ties · out-of-order producer clocks · complete-vs-incomplete scans · tombstones · canonical-hash golden fixtures · **every communication crash boundary** (send-succeeded/record-missing; record-exists/send-not-attempted; unknown; ack; duplicate suppression) · `SQLITE_BUSY` · disk full · malformed spool item · poison/dead-letter · drainer restart · dual-write mismatch · idempotent legacy import · projection rebuild parity · OTel duplicate/delta fixtures · collector outage · real shell door → CLI → SQLite → reader integration.
- **Trust metrics:** emit attempts, committed, spooled, rejected, duplicate ids, oldest spool age, replay failures, dual-write mismatches, raw-by-caller, unacknowledged-delivery age, projection lag, migration integrity failures.

## 16. v1 UI (F8)

Three questions: *What needs me now? What happened, and why? What changed or became untrustworthy?*

- **Attention queue:** failed dispatches, unacknowledged tasks, overdue, orphaned, broken emitters/spool.
- **Lifecycle timeline — the channel:** the communications stream threaded by work item / reply chain; full bodies per F7; FTS; one message's complete lifecycle (intent → attempts → ack → reports → closure) inspectable end to end.
- **Trust/gaps surface:** gaps counter (every gap: which caller, why unclassifiable, which door should replace it, communication vs machinery), malformed counters, spool state, dormant emitters, provenance/freshness badges.
- **Thumbnail grid + one read-only live pane:** capture-pane sampler + ttyd `attach -r`; retained against review advice — substrate-independent, weekend-scale, and the founding ask ("is my fleet alive" precedes "what needs me").
- Minimal identity context (fleet/bot cards enough to navigate) — full org chart, library, equipment, utilization, PWA deferred to Phase 6.
- **Required panel states everywhere:** first load / legitimately idle / emitter disabled / stale / partial source / malformed / unreadable / daemon disconnected / reveal denied / unknown — with last-successful-observation, provenance, freshness, remediation. **Never render zero when the source is absent** (brief's degraded/omitted philosophy). Design pass owes: semantic state colors with non-color equivalents, stable ordering under live updates, preserved focus, reduced-motion, keyboard nav, WCAG contrast, accessible alternatives to ANSI. Mobile intent: **awareness/triage only** in v1.
- The plane consumes the `brief` service layer for its joins wherever brief already answers the question.

## 17. Operator experience

Golden path: `claudlobby plane init | start | status | doctor | open`. Clocks: existing fleet → useful dashboard < 5 min; returning operator after 3 months → health/URL/next action < 60 s; symptom → understood lifecycle < 10 min. `/healthz` + readiness: schema version, db path, last successful write/projection, spool depth + oldest age, migration state, collector/OTel status, stale-emitter detection, exact corrective commands. The plane never alerts through the fleet it observes; it has its own local service-health path ("browser does not load" is not failure observability).

## 18. Phased sequence

- **Phase 0 — reconcile facts:** ✅ COMPLETE — baseline refreshed; capabilities re-verified; landed prerequisites removed; the callsite/state-store inventory delivered and ref-pinned (`documentation/plans/2026-08-25-phase0-door-inventory.md` @ origin/main `e9311da`).
- **Phase 1 — lock the semantic kernel:** rule §19's items; ratify identity, envelope, ordering, privacy, vocabulary, communications model, task state machine, spool, schema compatibility, workstream migration. **No UI.** ✅ COMPLETE (2026-08-23, docs-audit-verified 2026-08-28) — executed task-by-task from its implementation plan, shipped commit `b696603` (PR #1341); post-ship independent review's 13 findings fixed in `6a005e2`. The plan and its Outcome section (recorded 2026-08-28 in #1384) are in git history; see PR #1341 and `CHANGELOG.md`.
- **Phase 2 — headless vertical slice:** `task contract → message intent → transport attempt → acknowledgement → progress → completed/failed/blocked/overdue/orphaned`, exposed via CLI + SQLite + one reader/service layer + doctor/status + projection rebuild. Dual-write canary beside JSONL. ✅ COMPLETE (2026-08-26/27, docs-audit-verified 2026-08-28) — split across PR-A (ingest daemon/shim/host-service units/parity, dormant, commit `df43c70` #1345) and PR-B (five doors dual-write — dispatch-task/report-back/tg-post/briefing-trigger/workstream-update — behind `PLANE_EMIT_ENABLED=1`, session identity, Pi-verified latency budgets, commit `c34f12d` #1372), plus a post-merge 8-reviewer gauntlet fix round (`039ede4`). The Phase-2 plan and its Outcome section (recorded 2026-08-28 in #1384) are in git history; see PRs #1345 and #1372 and `CHANGELOG.md`. Operational canary-rollout status (§4's live rollout ladder onto a real fleet) is fleet-config-scoped and not verifiable from a repo checkout alone — not claimed here either way.
- **Phase 2b — registry lane (the host/vault/fleet/bot walk made real):** migration 0002 adds the remaining construct tables `registry_snapshots` and `metric_samples` (the `workstreams` construct and all stream kinds landed in 0001; 2b adds the workstream DOOR + contract) (envelope-bearing, F16 pattern; writes ride the same emit spine). Pydantic payload contracts for the six entities — **field lists FINAL in §9b**, reflecting the review deltas: minted uids (F10), volatile fields OUT to presence/health (F12), `FleetPayload.groups` (F5), BotPayload separating actor/instance/session. Emitter moments: `generate` (cause=generate, carries `vault_rev`), the probe loop (cause=probe: hardware + system facet), `declaration_observed` on every newly seen vault revision even when resolved state is unchanged. Scan semantics: `scan_id` for audit grouping; tombstones only from complete enumerations (emitter-owned rule; partial scans self-heal via the hash gate). Projection loader rebuilds `reg_hosts/vaults/fleets/bots/projects/library_items` idempotently (hash-verified against files); SCD2 + `registry_changes` views. **Closes Phase 1's identity loop:** the generate-time pass confirms provisional actors (`provisional=0`) and mints `bot_instance_uid`s, so lazy-minted identities stop being provisional the first time the registry observes the declared roster. Doctor surfaces: provisional actors, composed-hash drift, reconcile-check failures. Scan tests (round-3 F11): matching scan_id validates tombstones; incomplete scan invalidates; mismatched scan_id invalidates; empty-but-complete scan tombstones everything in scope. Sequenced after Phase 2 (the slice stays narrow) and **before Phase 4, which renders identity context from these projections**; Phase 3 can run in parallel with it.
- **Phase 3 — commodity telemetry pilot:** OTel + LangSmith on one canary bot; delete redundant roadmap surfaces on evidence. **[2026-10-04 amendment, #2145 P1]** "OTel + LangSmith" becomes native OTel normalized into the plane (#2145 P2); LangSmith is out of scope (§12).
- **Phase 4 — minimal operator plane:** F8's five surfaces over the proven slice.
- **Phase 5 — organizational learning:** deliberations, independent contributions, synthesis, preserved dissent, decisions, outcome joins — only then consensus-learning claims.
- **Phase 6 — broader cockpit:** org/interaction graph, equipment, library, utilization, PWA, management verbs (equip first, through git), terminal breadth.

## 19. Phase-1 items — status after the 2026-08-19 ratification pass

Operator-ruled (locked as forks F16–F18; F16 later superseded by **F16-v2**, constructs + one events log, 2026-08-23): ~~envelope physical form~~ · ~~`blocked` semantics~~ → **two events, legacy maps terminal** · ~~backfill posture~~ → **clean epoch + selective import**.

**PHASE-1 EXECUTION RECORD (2026-08-23):** the kernel is BUILT — Tasks 0–10 executed subagent-driven from the plan (commits `c9cf5bc`…`cf3a145` on this branch), TDD throughout, every file byte-diffed against the plan. **84 plane tests green** including the full crash battery on first contact (25-writer burst loses nothing; ledger↔family 1:1 under load; both derivation fixture suites; EQP mutation test; readonly→spool→drain round trip). Bench (local Mac, informational): warm p50 1.1ms, burst 25/25 committed; **the machine gate produced its first real finding — `task-status` p50 ~355ms (structural: the correlated per-assignment `ORDER BY ingest_seq LIMIT 1` subqueries walk `idx_events_kind_seq` instead of an assignment-scoped index; index-assisted, no bare scan)** — a named Phase-2 optimization item; the Pi run (binding) is expected to fail the same query and formally reopen the F16-v2 flip evaluation exactly as designed. Item statuses: canonical-bytes spec → DELIVERED (`plane/canonical.py`, golden fixtures); DDL → DELIVERED (migration 0001 incl. workstreams); ingest choice → harness DELIVERED, **Pi numbers PENDING (operator hardware)**.

Remaining — technical, owned by the implementation plan, no operator ruling required:

1. **Canonical-bytes spec** — full definition (encoding, Unicode normalization, numeric representation, null/default inclusion, path normalization, key ordering, serializer version, hash algorithm) + golden fixtures.
2. **Ingest implementation** — direct writer vs Unix-socket daemon, decided by the §14 Pi benchmarks; CLI contract identical either way.
3. **Exact DDL for every Lane-B family** — mechanical consequence of F16 + the model sections. *Schema-change regime — **disposable-until-cutover** (2026-08-20 walk, follows from F18):* pre-cutover the db is throwaway — JSONL remains the record (dual-write), rows are validation exhaust, and a schema change is DELETE-AND-RECREATE with schema files edited freely; no migration ceremony, no compatibility obligations. **Cutover (the F18 epoch start, per fleet) is the explicit event where discipline activates**: applied files freeze, changes become new numbered files, downgrade-refusal arms, and §15's migration-test obligations begin. What exists from day one is only the version stamp + ~30-line runner — the same code in both regimes (fresh db: replay files in order = create the schema), kept so cutover has a hook instead of a retrofit. No autogen, no down-migrations, no data transforms, ever. Split by phase: kernel = **migration 0001** (ingest ledger, identity, communications, work_items, assignments, **workstreams** — pulled forward round-5/F7 because the events stream already declares the workstream kind and the §14 workstream-status bench query needs the construct; its DOOR and contract stay Phase 2b — and the `events` stream with all five kinds declared), owned by the Phase-1 plan; remaining constructs (`registry_snapshots`, `metric_samples`) = **migration 0002**, owned by the Phase-2b plan (§18) — entity payload FIELDS are final in §9b. **[2026-08-28 docs-audit correction: this numbering drifted before Phase 2b started.** Migration 0002 was claimed instead by the Phase-1 post-ship review fix — `idx_events_task_assignment`, the task-status index (commit `6a005e2`), confirmed present at `claudlobby/plane/migrations/0002_task_status_index.sql`. The Phase-2 plan (§7, now in git history) already disclosed the renumbering: the registry-lane constructs move to **migration 0003**, still unbuilt as of this addendum.]
4. **Claudron confirmations** — ANSWERED on Claudron#145 (2026-08-23): `fleets/` is a RESERVED consumer namespace; one vault per consumer invocation. Issue stays open only for the one-line folder-contract doc amendment.
5. **PHASE-1 GATE: LIFTED by operator decision, 2026-08-23.** Nine external review rounds (2 structural → 9 editorial; every implementation-blocking finding closed with executed probes; final open items were prose-summary drift, resolved above + governed by the precedence rule). Entry conditions adopted from the reviewer's standing requirements: (a) the loop's probe suite ships as in-repo tests exactly as planned (matrix, nine-case reducer, crash battery, EQP mutation test); (b) both derivation fixture suites pass before any timing run; (c) the Pi benchmark protocol is mandatory — five runs per query, p50 ≤ 50 ms at the stated seed, no unindexed `events` scan, machine-checked exit, and the F16-v2 flip formally reopens on failure.
6. **Round-2 closure (2026-08-24):** all ten implementation-blocking findings amended into this spec + the Phase-1 plan; executable probes rerun on the amended artifacts; Phase 1 remains GATED until the reviewer accepts the closure table. Session-identity ruling upheld by the reviewer (resume retains the id — official docs) with the F12 refinement adopted: session_uid = transcript identity, `process_uid` distinguishes concurrent resumes, SessionStart hook derives+exports, empty platform id rejected. **Mechanics assignment (round-3): the SessionStart hook, `process_uid` minting, and their tests are Phase-2 door work — named deliverables of the Phase-2 plan, not prose** (the Phase-1 kernel ships only `derive_session_uid`). **Resume-retains-id now EMPIRICALLY confirmed** (2026-08-25): the design session's own transcript — one id, one file, 2026-08-08→08-22, across a terminal death, multiple /login cycles and daily restarts — corroborating the reviewer's docs-based finding with observed behavior. **[2026-10-04 amendment, #2145 P1]** The SessionStart hook and `process_uid` minting are **superseded**: the doors derive the uid from the caller's own session-id env — #2145 F1(c) as ratified (A-F1 declined 2026-10-05); the hook retires with the digest in #2145 P3. (This note cites #2145 by number because this document's own §16 is the v1 UI; the doors themselves ship in #2145 P1's second half, so the note records the ratified design, not a shipped door.)
7. **Shipped-branch review closure (2026-08-24, PR #1341).** The independent review of the SHIPPED kernel returned 4 blocking + 9 should-fix findings; all 13 verified against code and spec, all confirmed, all fixed in one post-review commit with each counterexample pinned as a regression test (`tests/test_plane_review_fixes.py`). The contract-relevant rulings this locked into the kernel: **(a)** the wire envelope carries `schema_version` (stamped at finalize, preserved verbatim through spool and row; unsupported versions are ContractViolation — loud on emit, quarantined on drain — satisfying §10's versioned-envelope + unsupported-version-quarantine clauses); **(b)** capture config distinguishes ABSENT (documented default: metadata) from BROKEN (CaptureConfigError, loud — the no-silent-switch rule applied to F23), and emit validates the RAW request before capture transforms it, then the transformed form again, so §8's authored-over-cap-REJECTS holds in metadata mode; **(c)** `TASK_STATUS_SQL` implements §8's evidence-based ladder below the task-event tiers (created_not_sent → dispatch_failed / pending_unacknowledged → open, derived through the dispatch transmission chain; a failed attempt with a retry in flight reads pending, an attempt whose own verdict is failed reads dispatch_failed); **(d)** duplicate replay verifies the INCOMING family equals the ledger's stored family and the family row's ingest_seq matches the ledger's (idempotency conflict is ContractViolation, never "duplicate" success); **(e)** spool durability tightened — write-all loop, unique O_EXCL 0600 tmp names, parent-fsynced first-use directory creation, claim-by-rename draining with dead-pid recovery, envelope shape validation with empty-batch quarantine, bounded retry history; **(f)** the migration runner refuses a RACED newer version (DowngradeError), and migration **0002** ships `idx_events_task_assignment (assignment_id, ingest_seq) WHERE kind='task'` — the Pi-measured 318ms→1.2ms task-status fix (§14 gate re-passes 4/4). The F16-v2 flip evaluation the Pi failure formally reopened is CLOSED as shape-stands: the defect was index selection inside the shape, its fix is itself a partial index, and three sibling queries on the same events table pass with ~25× margin.
8. **Decision-framework ruling (2026-08-24, operator): hardware measurements inform BUDGETS and PROCESS choices, never MODEL SHAPE.** Claudlobby is a general framework; the Pi is the *instrument* for the north star's cheap-hardware floor, not a design authority. Three categories, three rules: **(a) budgets** (50ms reads, 300ms cold emit) are product commitments derived from "runs on cheap hardware" — the floor host measures compliance, it does not set the number; **(b) process choices** (direct writer vs socket daemon, batching, WAL policy) are legitimately decided by latency measured at the floor, because they are deployment-envelope questions with no domain content; **(c) model shape** (tables, columns, semantics) is decided by domain correctness alone — a hardware miss opens a DEFECT INVESTIGATION, and any schema change proposed on performance grounds must independently justify itself as domain-correct (an index qualifies; a table collapse motivated by slow hardware would not). The former F16-v2 "flip on Pi failure" condition violated (c) and is RETIRED; in the one instance it fired, the hardware proved immaterial — the Mac failed the identical query identically, the fix was a domain-neutral index, and the shape ruling stood on domain grounds.
9. **#2145 P1 (2026-10-04):** item 6's SessionStart-hook mechanics are superseded by F1(c) as ratified (A-F1 declined 2026-10-05) — the task, report and message doors derive the caller's uid from its own session-id env, qualified by its agent CLI through `session_alias` (F2); `process_uid` is unminted once the hook retires (#2145 P3); §12 item 2's OTel direction is inverted (inbound, #2145 P2) and its outbound half deferred. The join this restores was first written by `lib/report-back.sh` from `data/.plane-session` (`86b4a987`, #1372) and silently lost when `c4682f7a` (#1989) deleted the script.

## 20. References

v1 draft (audit trail): `documentation/plans/2026-08-17-observable-plane-design.md`. External review: reconciled 2026-08-18; all factual claims verified (repo: `git log` on the five named commits; ecosystem: LangSmith trace-claude-code docs, Deep Agents async-subagents docs, code.claude.com monitoring-usage). Research memo: artifact "The Observable Plane" (2026-08-08) — note its §span-tracer claims predate the LangSmith plugin and are superseded by §12 here.
