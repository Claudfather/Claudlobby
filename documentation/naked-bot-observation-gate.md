# The naked-bot observation gate (#1168 Phase 3)

**What a bot receives when its fleet declares nothing.** Observed by composing a
real fleet and reading the result — never reasoned about from the source.

This is the gate Phase 2 has to clear. Each Phase 2 PR populates one entity
type's `DEFAULT_*`; this is what those PRs diff against, so a default that lands
shows up as a delta instead of being argued about in a review thread.

```bash
harness/naked-bot-observe.py                                    # human-readable
harness/naked-bot-observe.py --json                             # the record format
harness/naked-bot-observe.py --baseline documentation/baselines/naked-bot-2026-09-30.json
```

The last form is the gate: exit 1 and a per-(arm, entity type) list of what
moved. **A Phase 2 PR is expected to make it exit 1** — the requirement is that
the delta is named in the PR body, not that it is absent.

## The baselines — diff against the newest, cite the anchor

**Two files, and only ever two — WITHIN a schema.**

| file | what it is |
|---|---|
| `naked-bot-2026-09-18.json` | **The first SCHEMA 3 record** (`fa95ea6`) — adds the `shape:leaf-manager` arm (`Arm.teams` / `Arm.observed_bot`). Frozen — never overwritten. |
| `naked-bot-2026-09-30.json` | **The current diff target** — the `manager` role's `status` skill default (#2010). Replaced in place by each admission; its `ref` field says which commit it describes. |

Diff a new PR against the **current** file; a PR that diffed against the anchor
would re-report every previously-argued admission as its own delta, and the
reviewer would have to subtract history by hand to find the change under review.

**The current file predates the later guardrail, universal protocol and
`timezone` defaults**, so a run against it reports those too. Until it is
replaced, record your PR's base with `--ref <base> --json > base.json` and diff
with `--baseline base.json`.

**A schema bump is the one thing that adds a file instead of replacing the
current one in place.** `diff_reports` refuses to compare across schema
versions rather than half-comparing (a SCHEMA 3 record carries fields — e.g.
`observed_bot` — a SCHEMA 2 record never had), so a new schema starts a new
file, and the records of the old schema leave the tree: nothing current can be
diffed against them. Git history keeps them.

**The pre-registry anchor is in git history.** It was recorded at `b196936`
(Phase 1 merged, zero defaults admitted) in SCHEMA 2, and it is the one record
in which the estate's pre-registry behaviour is legible as a whole. Read it
with `git show 1117d40b:documentation/baselines/naked-bot-2026-08-11.json`; the
last SCHEMA 2 diff target is `naked-bot-2026-08-12.json` at the same commit.

**Intermediates are not kept, and this supersedes the "add a dated file per
admission; never edit one in place" line written in #1174.** That rule was wrong
in two ways, both visible one PR later: #1172 landed a second admission on the
*same day*, so the dated filename does not even disambiguate; and ten entity
types remain, so the rule grows a file per admission without bound while every
superseded file is exactly reconstructible with `--ref <sha>`. What has real
value is the pre-registry anchor and a single unambiguous current target.

The rest of this section describes the anchor, and holds for both except where
a finding below is marked resolved.

Recorded at `b196936` (Phase 1 merged, zero new defaults shipped), the last
commit at which the pre-change baseline is observable at all.

Fleet under test: one bot, one expertise, nothing else. `expertise` is a
**required** field, so a fleet declaring literally nothing does not validate —
that requirement is itself part of the baseline. The expertise is a single
sentinel line in the probe's own overlay, so any other prose in the composed
`CLAUDE.md` is attributable to a default or the template rather than to the role
that happened to be picked.

| type | tier | registry | composes an instruction | composes a file |
|---|---|---|---|---|
| expertise | INSTRUCT | — | *(no instruction surface — becomes the title + body)* | — |
| skills | INSTRUCT | — | *(no instruction surface)* | — (`.claude/skills/` exists, empty) |
| **protocols** | **INSTRUCT** | `shared-documentation` *(admitted after this baseline — §1)* | **6 sections** | — |
| principles | INSTRUCT | — | none | — |
| post_actions | INSTRUCT | — | none | — |
| guardrails | RESTRICT | `claudlobby-dev-in-projects` | 1 section | — |
| **permissions** | **RESTRICT** | **—** | none | `.claude/settings.local.json` — **7 allow entries, undeclared** |
| mcp | WIRE | — | *(no instruction surface)* | `.mcp.json` (`mcpServers: {}`) |
| tools | WIRE | — | *(no instruction surface)* | — (no `tools/` dir) |
| integrations · resources · lessons | WIRE | — | none | — |

The original `freshbox --strict` baseline on this fleet was **rc 0, "Self-contained"** — and see §3 for why
that is not a clean gate.

## Findings

Five, all measured on real composes at `b196936`. Each is a Phase 2 blocker or a
correction to the plan's evidence, not a nice-to-have.

Findings 1 and 5 are the same shape and worth reading together: **two entity
types already have a compositor-side default that does not flow through the
registry**, in a phase whose stated position is that no new default has shipped.

### 1. A naked bot receives an INSTRUCT-class instruction that no registry entry accounts for

`composer.py:1554-1557` appends the `shared-documentation` protocol whenever
`paths.shared_docs` is truthy:

```python
protocol_names = list(bot.protocols)
if paths.shared_docs and "shared-documentation" not in protocol_names:
    protocol_names.append("shared-documentation")
```

It lands **six** `###` sections on a bot that declared no protocols: *Shared
Documentation, Pre-Work Checks, Writing Convention, INDEX.md Maintenance,
Lifecycle, Promotion Flow*.

`protocol_names` is the **already-merged** value, so this append happens
downstream of the `_merge_lists` pathway the registry feeds. It is a fourth
resolution pathway for an INSTRUCT type, with no membership test written against
it and no way to switch it off — see §2.

The registry's claim that no INSTRUCT default is present is true **of the
registry** and false **of the bot**. That gap is exactly what the plan's hard
requirement — "spun up and what lands OBSERVED, not reasoned about" — exists to
catch, and reading `defaults.py` alone would never have shown it.

> **RESOLVED — the entry is now registered, and two claims above are corrected.**
>
> `shared-documentation` is `REGISTRY["protocols"]`, `grandfathered`, removable
> with `system_defaults.protocols: false`. The default path composes
> byte-identically: same `sha256` before and after, and the `[baseline]` arm's
> only delta is `registry_entries: [] -> ['shared-documentation']`.
>
> **"Whenever `paths.shared_docs` is truthy" is not "unconditional".** Measured:
> a **root-mode** naked bot (no `--fleet`) composes no shared-documentation
> section at all, because `Paths.shared_docs` is None without a `fleet_dir`. The
> append fired for every *overlay-mode* fleet — which is every real fleet on this
> estate, so the effect was estate-wide — but a default moved into `load_fleet`'s
> merge ungated would have newly instructed every root-mode bot. Hence
> `defaults.AVAILABILITY_GATES`. **This gate observes overlay mode only**, so it
> could not have shown that; see *What the gate does NOT cover*.
>
> **A second, worse instance found while arguing the tier test.** A bot with
> `claudron_vault_path` set composes the template's vault section — *"reached
> through the Claudron door, NOT by reading a raw doc tree"* — and then this
> protocol telling it to hand-scan `planning/active/INDEX.md`. Both land in one
> file; the append never checked for a vault. That is a live contradiction in
> composed instructions on every vault-wired bot, and it pre-dates the
> registration. It is why the entry is `grandfathered` rather than argued as
> clearing the INSTRUCT bar — it half-fails it.
>
> **FIXED in #1172, which is what keeps the grandfathering defensible.**
> `protocols` now carries two mutually exclusive shared-documentation entries —
> `shared-documentation` (hand-scan, byte-for-byte unchanged) and
> `shared-documentation-vault` — and `defaults.Facts.vault_wired` picks one. Measured: the vault arm's composed
> `CLAUDE.md` moves (`2801aa9fb25b` → `c6fe12210fcc`) and the no-vault arm does
> not (`322e074b9a17` unchanged).
>
> On this estate the contradiction was **literal, not stylistic**:
> `CLAUDRON_VAULT_PATH` is `…/local` and the fleet's shared tree is
> `…/local/<system>/<fleet>/shared`, so the INDEX files the protocol named ARE
> vault files — confirmed with `is_relative_to`, and `claudron lookup` returns
> `shared/planning/active/*.md`, so the door covers plans as well as knowledge.
>
> `shared-documentation-vault` is the gate's **first non-grandfathered INSTRUCT
> entry** — a genuinely new instruction, landed through the deliberate act
> `test_defaults_registry.py` requires rather than by inheriting the permission
> the grandfathered entry earned.

### 2. The per-entity-type opt-out surface does not exist for 11 of 12 types

> **PARTLY RESOLVED — now 8 of 12.** `system_defaults.protocols` exists and is
> measured working (the `optout:protocols`
> arm's composed instructions move). `system_defaults.skills` exists too
> (#2010), but its only default is the manager role's `status`, and the
> `optout:skills` arm composes a single non-manager bot, so the gate cannot see
> that opt-out move; `tests/test_manager_status_default.py` pins it instead.
> `system_defaults.resources` (#1168) switches off the `timezone` default.
> Eight types still have no opt-out. An unrecognised key is still ignored, but
> `config validate` and `generate` now name it (`unknown-key`, #1807), so a typo
> can be told from a working opt-out. The measurement below is from before that.

`SystemDefaultsConfig` reads exactly five keys: `enabled`, `hooks`, `timers`,
`observability`, `guardrails`. Of the twelve entity types, only `guardrails` has
an opt-out at all.

Measured across all twelve `optout:<type>` arms — every one is a **no-op**, and
`generate` exits 0 with no error or warning. The `control:unknown-key` arm
(`system_defaults: {not_a_type: false}`) behaves identically, so **a fleet cannot
tell a working opt-out from a typo.**

This corrects the plan's Evidence section, which reads:

> **Opt-out surface generalises**: `system_defaults` is already per-key.

It is per-key, but over a fixed set of five keys, only one of which is an entity
type. The plan's checklist item — *"for each of the 12 types,
`system_defaults.<type>: false` demonstrably removes the default"* — is **not
satisfiable today** for eleven of them. Phase 2 has to build that surface, and
an unrecognised key should be rejected rather than silently dropped.

**Positive control, and it is load-bearing:** `system_defaults.guardrails: false`
*does* remove its section, and so does the `system_defaults: false` kill switch.
Without that control, eleven no-ops would read as eleven findings rather than one
finding plus a working instrument.

### 3. The fresh-box audit cannot see the tier the gate exists to protect

The plan named the former `claudlobby freshbox` route the **primary** instrument;
its audit now runs through `claudlobby config validate --runtime`. On the naked
fleet the original audit reported `OK — Self-contained` at rc 0 while the bot carried six
undeclared protocol sections.

`freshbox.py` never opens `CLAUDE.md` (zero matches). It audits **grants** —
`settings.local.json`, `.mcp.json`, `bot.conf`, rendered `tools/`. Composed prose
is not a grant, so freshbox is blind to the INSTRUCT class **by construction**.

It remains correct for the WIRE/RESTRICT half and this harness runs it through config validation and
records its verdict. But it is a floor, not the gate: an INSTRUCT default could
land fleet-wide with freshbox green throughout.

### 4. Populating a registry constant would change nothing — the wiring is absent for 11 of 12

> **PARTLY RESOLVED — now 8 of 12, and the second wiring is NOT the first one's
> shape.** `protocols` resolves through `defaults.resolve()` in `composer.py`,
> deliberately **not** through `load_fleet`'s `_merge_lists`: its entry is
> availability-gated on `Paths.shared_docs`, and `load_fleet` takes a bare path
> and never learns whether the fleet is overlay- or root-mode. So the
> "compositor-constant pathway" is not one pathway repeated — a Phase 2 type
> whose default is conditional on anything filesystem-shaped needs the composer
> seam, and one whose default is unconditional needs the config seam. Deciding
> which is part of each type's PR, not a detail of it.
>
> **The two seams are not equivalent modulo the condition, and the difference is
> not visibility to a reader — it is validator coverage.** A `load_fleet`
> default lands in `bot.<type>`, so `validator.py` checks that every named entry
> exists in the library, and every `FleetConfig` consumer can see it. A composer
> default never enters `BotConfig`: **`config validate` sees it only where it
> asks the composer for the effective set** (it does for skills), so a
> protocol entry naming a missing library file passes validation and is left
> out of the composed `CLAUDE.md` without an error, on real fleets, only for
> the fleets that did not opt out.
>
> `tests/test_defaults_registry.py::test_every_registered_entry_resolves_to_a_library_file`
> covers the shared `library/` for all twelve types, which is the cheap half. It
> cannot see a **fleet overlay** shadowing `library/protocols/`, and nothing does
> today. Choose the seam knowing that, and prefer the config seam wherever the
> default is genuinely unconditional — otherwise the estate ends up split into
> validated and unvalidated halves for reasons nobody chose.
>
> The text below is the finding as first measured, before those types were wired.

`config.py` imports the registry and consumes exactly one thing from it:

```python
DEFAULT_GUARDRAILS = _defaults.DEFAULT_GUARDRAILS      # config.py:597
```

Nothing feeds `resolve(<type>)` into the merge for the other eleven types. The
`DEFAULT_* → _merge_lists` wiring exists once, hardcoded for guardrails at
`config.py:1587-1597`.

Measured, with both halves of the control:

| what | result |
|---|---|
| `doctor` (a **real** skill) placed in `REGISTRY["skills"].entries` | **no symlink composed**, `.claude/skills/` empty |
| the same `doctor` **declared** in `fleet.yaml` | `.claude/skills/doctor -> …/library/skills/doctor` |

So the registry is the source of the **decision** but not yet of the
**behaviour**. This matters more than it looks: a Phase 2 PR that populates a
constant would pass every unit test asserting on the registry, ship, and change
no bot. The harness reports this as `UNWIRED DEFAULTS` (`baseline_inert_defaults`
in the JSON) so it cannot land silently.

This qualifies the plan's framing — *"add constants to a pathway that already
exists"*. The **fleet-declared** pathway is universal across all 12 types
(verified: `_coerce_bot` merges every type including `mcp`/`tools` via their
type-specific mergers). The **compositor-constant** pathway is not; it exists for
one type.

### 5. `permissions` has a compositor-side default too — same shape as §1, different tier

A naked bot's `settings.local.json` carries **seven** allow entries while
`permissions` is empty in both the registry and the composed section:

```
Glob, Grep, Read,
mcp__plugin_telegram_telegram__{reply, react, edit_message, download_attachment}
```

Provenance: `composer.py:2039` (`BASE_TOOLS = ["Read", "Grep", "Glob"]`) and the
telegram tool list at `composer.py:1881-1884`. Both are hardcoded composer-side
constants, outside the registry.

This is **less alarming than §1 and still in scope**. A base allow-list is
deliberate, it is RESTRICT-tier rather than INSTRUCT, and freshbox confirms every
entry traces to an equipped source. But `REGISTRY["permissions"]` currently reads
`_UNARGUED` — *"no default argued yet"* — while a default demonstrably ships.
That is precisely the ambiguity F4 exists to remove: absence in the registry must
not be able to mean both "decided" and "nobody looked", and here it means neither
— it means "decided somewhere else".

Phase 2's `permissions` PR should either move these into the registry or record
in the disposition that a compositor-side base list exists and is deliberately
not registry-managed. Either is fine; silence is not.

**Only caught because of the content probe.** `.claude/settings.local.json` is
present on a naked bot either way, so a path-only inventory reports "no change"
for anything landing inside it — the gate was blind here for two of twelve types
until the probe was added.

## What the gate does NOT cover

- **Overlay mode only — every arm passes `--fleet`.** Root mode (composing
  a repo-root `fleet.yaml`, no `--fleet`) is never composed, so any default whose
  presence differs between the two modes is invisible here. That is not
  hypothetical: `shared-documentation` composes in overlay mode and **not** in
  root mode, and this gate reported it as unconditional across every arm because
  every arm is overlay. A root-mode arm would have shown it. Adding one is
  cheap — the probe writes `fleet.yaml` at the export root instead of under
  `local/`, and drops `--fleet` from both subprocess calls.
- **One bot, one expertise — plus, as of PR4 chunk 4, one manager shape.**
  `shape:leaf-manager` composes a `teams:` fleet (`nakedmgr` managing
  `nakedbot`) and observes the manager, closing the gap this bullet used to
  name: `REGISTRY["protocols"].roles = {"leaf-manager": ("checkin",)}`
  (chunk 3) is visible to `--baseline` because of it. `nakedmgr` resolves
  BOTH the `manager` and `leaf-manager` role predicates
  (`FleetConfig.manager_bots()` and `.leaf_manager_bots()` both name it),
  and `REGISTRY["skills"].roles = {"manager": ("status",)}` (#2010) is visible
  in the same arm. **A pure coordinator — a manager whose every
  in-fleet report is itself a manager — stays unexercised**: this arm's
  manager always has one non-manager report by construction, so a default
  scoped to distinguish a coordinator from a leaf manager needs its own arm
  before this gate can see it.
- **Fleet SHAPE is now covered on two axes.** `shape:vault-wired` exists
  because #1172 lived on an axis every other arm was blind to: the opt-out arms
  all vary what a fleet switched **off**, and that one varied how it is
  **wired**. `shape:leaf-manager` (PR4 chunk 4) adds a second: `teams:` naming
  a two-bot fleet instead of the one-bot fleet every other arm composes. The
  generalisation is still open beyond those two — multi-bot fleets past a
  single manager/report pair, per-bot `accounts`, an overlay `library/`
  shadowing a shared file are all shapes, and none is composed here. **When a
  default turns out to depend on a shape, adding the arm is part of the fix**,
  or the gate keeps certifying a fleet nobody runs.
- **The composed `CLAUDE.md` is compared by SECTION NAME, not by bytes.** A
  default that changes prose *inside* an existing section moves nothing this gate
  records. The byte-level before/after on the default path is a separate
  measurement and has to be run separately.
- **No bot is spun up.** This observes composition only. A default that changes
  runtime behaviour without changing composed output is invisible here; that is
  `validate-bot-change.sh`'s job.
- **`voices/`, `projects:`, and multi-bot fleets past two** are all out of
  scope by construction — no arm declares any of them. `teams:` is the one
  exception, and a narrow one: `shape:leaf-manager` alone declares a
  (manager, one report) pair; every other arm still declares neither.
- **Content-level change inside `bot.conf`** is not diffed. `mcp` and
  `permissions` get content probes because their files are always present;
  `bot.conf` does not, and a default landing there would show only if it also
  changed a section or an artifact path.

## Method

- **Exported, not composed in place.** `git archive` to a temp tree — history-free
  and attributable to a SHA. Two independent reasons force this: a checkout under
  a bot's `projects/` dir sits inside `…/runtime/bots/…`, which
  `path_audit._fleet_layout_needles` matches as fleet-owned by *shape*, so
  `CLAUDLOBBY_ROOT` reads as a cross-fleet leak and composition fails on a
  well-formed bot; and a gate must observe a named ref rather than whatever was
  uncommitted that afternoon. Same mechanism as `coldstart-harness.sh prepare`,
  without its host snapshot — no bot is spun up here, so there is nothing to reap.
- **The compositor under test is asserted, not assumed.** An editable install of
  the same package is normally importable; if the subprocess resolved that
  instead, every arm would compose against a compositor of unknown vintage and
  come back **green having tested nothing**. `_assert_compositor` refuses to run
  in that case. The failure mode being a PASS is why it is checked.
- **Every negative has a positive control.** `guardrails` for the opt-out, a real
  declared skill for the wiring. A probe that has not found something known is
  not yet evidence.

## Re-running it

```bash
harness/naked-bot-observe.py --baseline documentation/baselines/naked-bot-<date>.json
```

When a Phase 2 PR lands a default, the gate exits 1 and names the type. Replace
the current file with the new inventory rather than adding one alongside it
(see "The baselines" above).

Bump `SCHEMA` in the harness whenever the record's shape changes. Baselines
across schema versions refuse to compare rather than half-comparing; adding a
field without bumping it let the version guard pass and the diff then raise,
which is why the field access is defensive as well.

**`documentation/baselines/naked-bot-2026-09-18.json` is the first SCHEMA 3
record** (PR4 chunk 4 — `Arm.teams` / `Arm.observed_bot`, the
`shape:leaf-manager` arm). It cannot be diffed against a SCHEMA 2 record:
against one, the gate reports exactly one difference, `schema changed 2 -> 3;
baselines across schema versions are not comparable`, and exits 1. That refusal
is correct and is not something to work around — comparing a report to one
that lacks fields it has would silently under-report drift rather than name it.
That is why the two SCHEMA 2 records are in git history, not the tree (see "The
baselines" above).

**`documentation/baselines/naked-bot-2026-09-30.json` records the `manager` role's
`status` skill default (#2010).** Against an observation of `main` just before
it, the drift is two lines, both in the `shape:leaf-manager` arm: the manager
gains `.claude/skills/status` and the skill's grants. Every other arm composes
one non-manager bot and is unchanged. Diff later admissions against this file
(until it is replaced, see the note under "The baselines").
