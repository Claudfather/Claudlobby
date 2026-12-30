# Claudron Integration Guide

How claudlobby connects to [Claudron](https://github.com/Claudfather/Claudron) — the ecosystem's knowledge hub. Claudron owns the long-lived knowledge corpus in a **tenant-owned vault** (a private git repo of plain markdown); claudlobby consumes it. Claudlobby never stores the corpus, never forks Claudron's `SCHEMA.md` (the tri-repo schema SSOT), and never writes `runtime/`, `.env`, or operator PII into a vault.

The original receiving-side plan (EPIC #509) was closed 2026-07-24 as superseded by the cross-repo boundary-separation program. Its plan document is in git history for its reasoning trail; it is not a live plan. **This page is the current record of what's actually shipped.** Open follow-through work is tracked at #745; the rest of #1248 ("the five orphans of the closed #509 epic") closed on 2026-12-10. Claudron's side is Claudfather/Claudron#14.

## What works today (at v0.9.0)

> **Since v0.5.2 a vault needs its `.claudron-vault` identity file.** Claudron's walk-up detection binds only a directory that carries it (Claudron #183). After upgrading a host, run `claudron doctor --vault <vault> --fix` once, then push. Bots addressed by `claudron_vault_path` work either way. Bots that find the vault by walking up from inside it need the file.

**`claudlobby host doctor` checks for pending migrations** (Claudron #190, part C). For each vault this host holds that the fleet's bots are wired to (`claudron_vault_path`), it runs `claudron doctor --json --vault <vault>`. The call is gated on `"doctor"` in the capability probe's `data.capabilities`, never on the version. It reports pending migrations (D001, each with its id and title), the identity file (D007), and tracked files the ignore rules match (D008). Any other finding is counted, along with the command that shows it. It **never passes `--fix`**: applying a migration stays a human's job, through `claudron doctor --vault <vault> --fix` or `/claudna:claudron doctor`. The capability and doctor calls share one 60 s budget (`CLAUDRON_DOCTOR_TIMEOUT_S`) per vault. Validation and doctor reuse that answer within one request. An unavailable capability, timeout, invalid envelope or missing integer formats reads *unknown*, never a pass.

**`claudlobby config validate` warns (`claudron-migration`) on a session-loop bot whose resolving vault has a pending migration, D001, or unequal vault and engine formats.** For a pending migration or D001 it names the vault and the explicit human command `claudron doctor --fix --json --vault <vault>`; for unequal formats with nothing pending it gives both formats and asks you to check that the engine and the vault fit together. An unavailable migration check warns `claudron-doctor`. Other findings, including D007–D010 and structure codes, stay doctor's. These host-state checks warn by default; `config validate --strict` refuses on warnings. A bot with its session loop disabled does not trigger the probe. The retired `config plan` command is no longer an operating path; the warning's attachment to the Git update path is not described here.

- **Vault-based fleet overlays.** A `.claudron` file at the claudlobby root (shell-sourceable, gitignored) points at a vault; `claudlobby --fleet <name>` resolves the fleet overlay from `vault/<name>/` before falling back to `local/<name>/`. Uses claudron's `claudron.vault.detect` / `Vault.fleets` API when the `[vault]` extra is installed, with a manual bridge-file fallback otherwise.
- **Per-bot vault env.** `claudron_vault_path` in fleet.yaml (per-bot or `defaults:`) composes `CLAUDRON_VAULT_PATH` into `bot.conf`.
- **CLI lookup.** `claudron lookup` reads the configured vault through `CLAUDRON_VAULT_PATH`; bots may use its title and path pointers under their existing narrow grant. The retired `dispatch-task.sh` query-before injection and its `CLAUDRON_QUERY_BEFORE` / `CLAUDRON_QUERY_LIMIT` flags are not part of canonical `task assign`. No automatic vault context is added to an assignment.


## Fleet session loop (plan L2)

A vault-wired bot (`claudron_vault_path` set) runs the Claudron **session loop** by default: the composer installs the engine's three lifecycle hooks into the bot's `settings.local.json` and grants the narrow CLI verbs the model may call itself. Claudron owns *what fires when* — this section is the consumer-side pointer; the normative contract is [CLI_CONTRACT.md §Session-loop protocol](https://github.com/Claudfather/Claudron/blob/main/documentation/specs/CLI_CONTRACT.md#session-loop-protocol).

**What fires when** (the three composed hooks; budgets are contract):

| Event | Engine op | Budget | On expiry |
|---|---|---|---|
| `SessionStart` | `sync --pull`, then the recall brief on stdout (injected into context) | `2.0s` pull | brief renders from local state |
| `PreCompact` | the single capture prompt (block-and-instruct once) | — (no I/O) | — |
| `SessionEnd` | `sync --push` | `10.0s` push | push abandoned; **commits travel on the next session's push** |

Hooks **fail open**: any error (unresolvable vault, missing git, a stalled network) emits nothing on stdout, logs to `.claudron/hooks.log`, and exits 0 — a hook never breaks a session. The `10s` SessionEnd budget bounds **each git op** in the `sync` call, not just the network push; the write-lock *wait* itself is **not** bounded by it (`flock` blocks with no timeout), so a contended SessionEnd can run past 10s — still fail-open and lossless (see contention below). Claude Code's own hook timeout is the outer bound.

**One prompt on fleets (F1 is structural).** The composer sets **no claim env** — there is no `CLAUDRON_CAPTURE_OWNER` or holder variable. The single `PreCompact` capture prompt is claimed structurally: clauDNA's hook (the fleet default plugin) detects the engine's registered `hook pre-compact` entry and defers to it, so exactly one prompt fires. Bots without clauDNA get the engine's neutral prompt directly.

**Grants — narrow verb allowlist only.** The composer grants `Bash(claudron lookup *)`, `Bash(claudron recall *)`, `Bash(claudron capture *)`, `Bash(claudron status *)` — the read/write verbs a bot legitimately self-serves (manual lookup, `/claudna:capture` shelling the CLI). It **never** emits `Bash(claudron *)`: the wildcard would grant `promote`/`plug`/`unplug`/`config`/`migrate` and defeat human-gated curation (boundary spec §8). The settings-installed hooks are harness-executed and pass through no permission check, so they need no grant. A vault-wired bot therefore **cannot** run `claudron promote`.

**Known gap: no vault-hygiene guardrail yet (#745, open).** The grants above give every session-loop bot real write access to the tenant vault (`Bash(claudron capture *)`), but `library/guardrails/` has no rule yet governing what belongs in a capture — secrets, `runtime/` paths, operator PII. Bad captures can still be retrieved through a later lookup. Not this doc's to close; tracked at #745.

**Enable / disable.** `claudron_session_loop` is tri-state: default **on** when `claudron_vault_path` is set, **off** otherwise; set it explicitly only to override (e.g. `false` on a vault-wired bot meant to reach the vault by hand-run CLI alone — it then composes neither hooks nor verb grants). `claudron_session_loop: true` with no vault path is a `claudlobby config validate` error. Whether the composer adds the hooks is one test (`claudron_session_loop_composed`), and the composer writes its answer into the bot's `bot.conf` as `CLAUDRON_SESSION_LOOP=1` or `=0`; `claudlobby --json bot show BOT` reports it beside the composed `PreCompact` commands (`effective_configuration.precompact`, #1053).

**The composed hook block is a rendered copy of an owned surface** (register rule R3): its shape is fixed by the contract's normative snippet, and `tests/test_claudron_loop.py` carries the drift gate comparing the composer's output against the pinned engine's `claudron.hooks.settings_snippet()` (the L4 parity gate, runnable here).

**Each hook command names the bot's vault** (Claudron #183): `<claudron> --vault <vault root> hook <event>`. Walk-up binds only a directory carrying the `.claudron-vault` identity file, so the address makes the hook independent of the environment and working directory its session started with. The root is the bot's `claudron_vault_path`, with `~` expanded (the engine never expands one) and a relative path anchored at the bot dir. The engine resolves `--vault` ahead of `CLAUDRON_VAULT_PATH` and of walk-up from the working directory. A bot's `bot.conf` export already outranked its directory, so the vault it syncs does not change; a session-level override of the variable no longer redirects the hooks.

**Contention and push loss.** N bots on one host sharing one vault fire concurrent `SessionEnd` pushes. Engines that ship the vault write-lock (`locking.py`, post-0.2.0) serialize them on a `flock` — each holder's git ops are `10s`-bounded, but a waiter's lock acquisition is not, so the last of N contenders can wait roughly N × the per-op budget; the pinned **v0.9.0 ships the write-lock** (`claudron.locking.vault_write_lock`), so concurrent syncs serialize on that `flock`. The guarantee that holds at **every** engine version is the load-bearing one: **the hook never exits nonzero (fail-open), and `sync` commits before it pushes — so a raced or timed-out push loses no work.** What carries it home depends on the clone's state. A clone that is merely *ahead* pushes on its next `SessionEnd`. A clone that has *diverged* (another clone pushed first) is **not** reconciled by the hooks since Claudron 0.5.0: SessionStart only fast-forwards and SessionEnd only pushes (Claudron #156). A full `claudron sync` reconciles it, which is what `claudlobby/_runtime_scripts/vault-sync.sh` runs. Since Claudron 0.5.1 that reconciliation always happens in a throwaway worktree (Claudron #193): a conflict or a kill leaves the live vault byte-identical and is reported by path, so no environment switch is needed. That job is dormant by default, so **arm it on any estate where more than one clone pushes to the vault** (for example a Pi plus a workstation), or diverged captures stay local until someone runs `claudron sync`. The N-bot contention test (`tests/test_claudron_loop.py::TestSessionEndContention`, ≥8 bots) asserts exactly this and records the completed-vs-deferred push accounting. Operationally, the fleet's **weekly-restart stagger** spreads SessionEnd bursts so contention stays low; the host-level reconciliation job for that is `claudlobby/_runtime_scripts/vault-sync.sh` (F2(b), Claudron #43).

## Version pin and bump policy

The `[vault]` extra in `pyproject.toml` is **pinned** to a released Claudron tag — `@v0.9.0` today (git tag; Claudron is not on PyPI yet, so the pin stays a `git+…@<tag>` URL rather than a `claudron>=0.4,<0.5` range until a PyPI publish lands). The extra tracks the **compositor's API consumption** (currently `claudron.vault.detect` / `Vault.fleets`); bump it per Claudron release *after* claudlobby's vault-mode tests (`tests/test_paths_integration.py`, run with claudron installed) pass against the new tag. Never revert to a bare git URL — `tests/test_claudron_compat.py` enforces the pin.

**The Claudron paths this repo names.** `claudlobby/claudron_refs.py` finds each Claudron path or `github.com/Claudfather/Claudron` URL that the files this repo tracks write in one of four spellings (the spellings, the renamed files it cannot follow and the files it skips are in its module docstring), and the `claudron-refs-gate` job in `.github/workflows/conformance.yml` fails when one does not exist in Claudron at the revision in `claudlobby/contracts/claudron-docs.ref`. The job also fails when it cannot fetch Claudron at that revision, so a mistyped sha in the ref file shows as a red run, not a green one that checked nothing; re-run it after an outage. That file holds one full commit sha, never a branch name: a branch moves with Claudron and would turn every Claudlobby pull request red the day Claudron moves a file. The `[vault]` tag cannot be the revision yet. That tag, and Claudron's newest release, predate the `documentation/` layout (Claudron#231), so they still hold the `docs/` paths this repo no longer names. The author of a change that moves a reference to a path that exists only at a newer Claudron revision moves the ref to a revision that holds it. The pull request that bumps `[vault]` to the first release carrying the layout points the ref at that tag. A URL that names `main` resolves at the ref and passes with a note: it can still send a reader to a 404 after the next Claudron move. `python3 -m claudlobby.claudron_refs --claudron <Claudron checkout at the ref> --list` runs the same check locally; an absent checkout is an error (exit 2), not a skip.

**Per-host upgrade from 0.6.1 to 0.9.0.** Canary one host first. This jump crosses `m003` / vault format 3 and the 0.8.0 index rebuild. In order:

1. Review the candidate source and its dependency lock before changing the managed installation through the Git update path ([Managed Git delivery](../fleet-update-lifecycle.md#managed-git-delivery); installation preparation is in [Getting started](../getting-started.md)). The candidate dependency lock must include the required Claudron version; a `pyproject.toml` optional extra alone does not install it. Upgrade the host's separate Claudron CLI to v0.9.0 too if bots use another install. Do not apply the update to a host whose data root carries sealed-release history: that needs a reviewed conversion, which this guide does not describe.
2. From **one clone per vault**, a human runs `claudron doctor --fix --json --vault <vault>`; it commits the migration. Finish the normal vault push/sync so that commit reaches the other clones.
3. Run `git pull` on every other clone (vault-sync does this on its next run). Rebuild each clone's local index with `claudron index --full --json --vault <vault>` after pulling; the local index is not carried by the migration commit.
4. Re-run `config validate` against the installation's data root with its stable CLI; the `claudron-migration` warning is gone for the migrated vault. Then the operator applies the reviewed commit with `host update apply FULL_COMMIT` and inspects `host update status`.

Arm `claudna.harvest` only after this PR's pin and the migrated vault are on the host. The pin now provides capture/amend and subject filing, so the temporary `claudna-harvest-pin` warning is removed.

The MCP *server* install is deliberately **not** coupled to this extra: bots don't run in claudlobby's venv. The server is a host-level install (see Gated surfaces below).

## Compatibility floor

SSOT: `claudlobby/claudron_compat.py` — `claudlobby host doctor`'s `check_claudron` reads it and renders one row per entry; a unit test keeps this table in sync. Claudron's release numbers are **ordinal** — if their Gate G1 re-orders epics, version numbers follow ship order — so every gate below is the *capability*, with the release number only an annotation. Doctor honors that: it decides met/unmet by **probing the capability** (the `[vault]` import seam, or `claudron <verb> --help` on the host CLI), never by comparing version strings. `engine_version` from Claudron's capability probe is reported as engine *health*, not used as a floor trigger.

| Claudlobby surface | Requires (capability) | Slated release | Doctor state |
|---|---|---|---|
| vault-based fleet overlay resolution (paths.py .claudron bridge) | claudron.vault.detect / Vault.fleets API | 0.2.0 | probed (`[vault]` extra) |
| Agent vault lookup (composed instructions and check-in skill) | claudron lookup CLI | 0.3.0 | probed (`claudron lookup`) |
| fleet session loop — engine hooks installed per bot (plan L2) | claudron hooks install + per-event hook dispatch | 0.4.0 | probed (`claudron hooks`) |
| clauDNA harvest from a composed bot (CLAUDNA_HARVEST=1 → claudron capture --stdin / amend) | capture --stdin + amend --stdin with expect_trust (subject-filing), memory homes | 0.8.0 | probed (`claudron amend`) |
| MCP fragment library/connectors/claudron/connector.yaml | claudron-mcp stdio server | unbuilt — demand-gated | **parked (decision C)** — never "unmet" |

**Parked ≠ unmet.** A parked row is a surface deliberately *not built* under a recorded decision. Doctor never probes it and never renders it as a deficiency: warning about a door nobody shipped is the failure this check exists to stop making. The `librarian review sweep` row was **dropped** in this revision — `claudron review` does not exist at Claudron head, and its Claudlobby consumer (`lib/claudron-review-sweep.sh`) does not exist either, so the row gated nothing. It re-enters the floor when Claudron's E5 review queue ships and a consumer is built; it is tracked below until then.

## Decision C — amendment pointer (trigger 1 re-scoped)

Decision C (`documentation/decisions/2026-07-18-claudron-consumption-door.md`) parks the MCP fragment as demand-gated. Boundary spec §10.5.2 (`Claudron:documentation/decisions/005-claudfather-boundary-separation.md`) **re-scopes its trigger 1** after #644, and this is the Claudlobby-side record of that amendment:

- **Was:** "a fleet policy that needs per-tool vault-access permission scoping" — premised on a CLI-skill door being one blanket grant.
- **Is:** *adversarial-grade, non-circumventable per-verb enforcement.* #644's `tool_grants` + `tools.deny` already express the cooperative-grade split (`Bash(claudron lookup *)` allowed, `Bash(claudron capture *)` denied; deny wins) — that is **pattern**-grade, not structural, since an agent can spell an invocation many ways. Trigger 1 survives only where a fleet policy must hold against an agent trying to evade it.
- Trigger 2 is unchanged: a concrete non-clauDNA MCP consumer.
- The monitor is now a **named check**, not a human habit: this floor table's parked row plus the validator's CLI-door check (`validator.py`, `_validate_bots`).

The decision doc itself is amended in Claudron's boundary phase C1; this section is the pointer, kept where the monitor lives.

## Gated surfaces (not yet available)

Tracked, not built. Nothing here is a defect in a fleet that lacks it:

- **MCP fragment** (#511/#513, #251): `library/connectors/claudron/connector.yaml` and the `setup-system --with-claudron` host-level server install. **Parked under decision C** with the re-scoped trigger above — not merely "awaiting a release".
- **Librarian standing job** (#514): `lib/claudron-review-sweep.sh` draining `claudron review --json` weekly into a designated librarian bot. Waits on Claudron's E5 review queue.

## References

- Original plan (superseded, historical): EPIC #509 (children #510–#514, all closed); the plan document is in git history
- Current follow-through: #745 (open: a rule for what a bot may write into a vault note). The other residuals under #1248 closed on 2026-12-10: #560 and #562 are done, and #564 and #746 were closed until setup wires a vault for new teams, and can be reopened then.
- Claudron roadmap: Claudfather/Claudron#14 · MCP contract: Claudfather/Claudron#17
- Schema SSOT: `SCHEMA.md` at the Claudron repo root (their E1)
