# Runbook — the `vault-sync` host job

**What it is.** A dormant host job that runs Claudron's `sync` door on a
cadence against every vault that bots in this host's `local/` fleets are wired to (a root-mode fleet is not scanned; set `claudron_vault_path` to an absolute path), records each outcome
on the observable plane, and pages once when the state changes.

**Why it exists.** Claudron's sync fires only at session boundaries, under a
2-second hook budget, and reports to a log file *inside the vault it is failing
to sync*. A host wedged on 2026-09-09: every sync refused for twelve days,
printed success-shaped output, and **nothing scheduled ever looked**. The
sibling fixes stop the wedge happening. This is the job that notices one.

## Arming it

Dormant by default — `enroll: false` composes **no unit at all**. Armed, it
**commits and pushes** on every host it runs on, which is why it is opt-in.

In **that host's own** override, `~/.config/claudlobby/system.yaml` (a browser-set-up installation uses its own `host-policy/system.yaml`; `CLAUDLOBBY_HOST_SYSTEM_YAML` names another), not the packaged `claudlobby/system.yaml` (host jobs bypass the fleet merge —
`fleet.yaml` cannot reach them):

```yaml
host:
  jobs:
    vault-sync:
      enroll: true
```

then apply it with `claudlobby host update apply`, using the
stable installation CLI, and inspect it with `host update status` ([Managed Git delivery](../fleet-update-lifecycle.md#managed-git-delivery)). On Linux, inspect the enrolled
timer with `systemctl --user list-timers | grep vault-sync`.

Arm **one** host, watch `vault.sync_result` for a week, then arm the second.
`claudlobby host doctor --switches` lists the job either way, so the off state is
visible rather than merely documented.

**Backout limitation:** the current Git updater refuses removal of an already declared native unit. Setting `enroll: false` alone does not stop an installed timer. Keep its original configuration and use an explicitly reviewed operator stop until unit removal is supported; do not treat a refused update as a completed backout.

When you arm the job, inspect `state=` in the first few lines of `<data-root>/state/vault-sync.log`. If the
installed engine has no `sync --check` flag, expect `unknown`. Otherwise
that value describes the vault **before** that sync. A later manual
`claudron sync --check --vault <path>` can show a different state because
the sync may have changed the vault. The [offline rehearsal](#rehearsing-it)
supplies its own engine responses.

## Cadence

Every 15 minutes, on Linux and macOS. On Linux a randomised delay of up to 120
seconds keeps two hosts off the remote at the same instant; macOS has no such
delay. A run that was due while a Linux host was off is not made up for: the next
one comes about a quarter of an hour after the start at the latest. The cadence *is* the deliverable: it
bounds how long a wedge can sit unseen, which was twelve days.

## What it records

Metric samples per vault (subject `vault:<name>`):

| metric | meaning |
|---|---|
| `vault.sync_ok` | `1` / `0` — every run, both directions, so a missing sync has a denominator |
| `vault.sync_result` | `ok` / `warning` / `failed` on every run. A warning is a sync that succeeded but left files uncommitted (`left_behind_count` above 0) or whose commit did not take (`commit_error`). The log line gives only counts, of files left behind or not committed, and points at `claudron sync --check`; it names no file and never quotes the commit error, whose text names files. A warning pages no one: #1741 and #2268 own that. `vault.sync_ok` keeps the engine's own verdict, so it reads 1 on a warning run |
| `vault.state` | Claudron's `sync --check` verdict, or **`unknown`** when the installed engine has no such flag |
| `vault.ahead` / `vault.behind` / `vault.uncommitted` | from the `sync --check` output, read before the sync, when it carries them |

Each new failure state also produces a `vault_sync` system event with the exit code. The engine's own refusal text can name files, so it stays out of the event, the log line and the alert; running the same sync by hand, as step 1 below says, shows it.

**`unknown` is a real answer, not a gap.** Until Claudron's health door ships,
the job records `unknown` rather than inventing a state. A fabricated `clean`
is precisely the success-shaped output this program exists to end.

## When an ALERT fires

```
FLEET ALERT vault_sync_failed — vault sync FAILED for vault:<name> (state=…):
claudron sync failed (rc=<n>) -- run 'claudron sync --check --vault <path>'; this job never resolves
a conflict
```

1. **Run the check it names:** `claudron sync --check --vault <path>`. It
   reports the clone's state, not why the sync failed, so read the refusal by
   running the same sync by hand: `claudron sync --vault <path>` (the only
   form on an engine without `--check`). Name the vault as the job does
   (#1993). The walk-up form,
   `claudron sync --check` run inside the vault, finds nothing on a 0.5.2+
   engine until the vault's `.claudron-vault` identity file is committed.
2. **The job does not fix anything, by design.** It never resolves a conflict,
   aborts a rebase or expires a lock — Claudron's `sync` does those or refuses
   them, and a scheduled door that rewrites a tree under a running fleet is the
   failure mode, not the remedy.
3. Typical refusals and where they are handled: a stopped rebase and a
   side-branch clone are Claudron's `sync` to abort or refuse; a stale lock is
   its lock handling. This job reports them.

The first failed sync sends an alert. While sync keeps failing, a change
in the pre-sync health verdict sends another alert. Identical failures
stay quiet. The first successful sync after a failure sends one recovery
notice.

The debounce marker holds `ok` or `bad:<health-verdict>`, so a verdict that
changes while the sync keeps succeeding — `clean` → `unknown` because
`sync --check` stopped answering, and back — pages **zero** times.
Measured: three ticks across that transition, marker `ok` throughout, no page,
while a real failure on the next tick paged normally.

It is **recorded, not lost**: every tick writes a `vault.state` sample, so the
change is on the plane. `plane samples` reads only registered metrics, and
`vault.state` is not one, so `plane samples` cannot read it; the job's log line
carries it as `state=`. Do not wait for a page. That gap is deliberate rather than overlooked — a verdict
change with a succeeding sync is a softer signal than a failed sync — and it is
tracked as #1741, so whoever meets the decision makes it rather than inheriting
this answer by accident.

**The verdict is `unknown` until the engine carrying `sync --check` is pulled on
this host — not "for now".** The flag exists: it landed in Claudron on
2026-09-22 (PR 162, merge `cd720eb`, `claudron/cli.py`). It reaches a host only
when that checkout is pulled, which is its own open problem (#1251). So the
condition is a **pull**, and stating it that way is deliberate: an earlier draft
of this line said the flag "does not exist yet", which was true when written and
stops being true with nobody editing the file — the reader then trusts a word
that has already expired. Measured on this host at the time of writing:

```
$ claudron sync --check --json
claudron: error: unrecognized arguments: --check     # rc 2
```

rc 2 is argparse's usage error, which is exactly what this job records as
`unknown`. **Check it rather than trusting this paragraph** — run that command
in the vault. If it answers an envelope, the engine is current here and the
verdict will be a real one.

## Reading the history

```
claudlobby plane samples vault.sync_result --kind vault --subject vault:<name> --since 7d
tail -n 50 <data-root>/state/vault-sync.log
```

`<name>` is the vault folder's name. The job's `vault_sync` events are
host-level, so `event list` does not show them. Samples are kept 30 days.

The samples answer "when did this vault last sync successfully, and how often
does it fail" — the denominator the hook-only path never had.

## Rehearsing it

From a development checkout with tmux installed, run

```bash
python3 bin/test-local.py -m harness tests/test_vault_sync.py
```

The test runs the scheduled job in a disposable root with a private Plane
and two real tmux manager sessions. A stub supplies the Claudron responses.
It checks a clean run, a stopped rebase, repeat suppression, recovery and a
change from an unavailable check to a clean verdict while sync still fails.
It checks which manager receives each alert with and without a declared
recipient. No live vault or external chat is required.
