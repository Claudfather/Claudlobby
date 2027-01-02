# Validating the cold-start path

Sibling of [`validating-bot-changes.md`](validating-bot-changes.md). That one covers changes to
how a *bot* behaves at runtime; this one covers changes to what a *brand-new user* is told to
run. The gate itself is stated in the root `CLAUDE.md` under **"Validating changes to the
onboarding path — MANDATORY"** — this document is the method behind it.

## Why a warm checkout cannot do this

Three independent blind spots, all pointing the same way:

| Blind spot | Consequence |
|---|---|
| The maintainer checkout has a long-standing `.venv`, `local/`, `.env`, and configured `~/.claude` | The documented install is never re-executed |
| CI installs on `ubuntu-latest` via `setup-python` — never externally-managed | PEP 668 cannot fire, so the blocker is invisible to the suite |
| An agent auditing its own project may carry prior knowledge in memory | It routes around gaps silently and reports success |

Historically, `pip install -e .` was the first command in the README and failed on both
first-class host families for months, against a fully green test suite (#947). The current
managed-installation walkthrough uses a different bootstrap.

## The metric is exploration, not success

A capable engineer or agent will get almost anything working eventually. That makes "did it
work?" nearly useless as a signal — it measures persistence, not documentation.

Count **exploration events** instead. An exploration event is any moment you:

- ran a documented command that failed and had to find an alternative
- read source code to learn how something works
- guessed a value, a path, or a flag
- applied knowledge that is not on the page
- performed a step the docs never mentioned

**Every one is a documentation defect, whether or not you solved it.** Record each as: what you
were trying to do → what the doc said → what actually happened, *quoted verbatim* → what you did
instead. Report the total as a headline number.

## Level 1 — the mechanical gate (always runs)

`tests/test_cold_start_contract.py` runs inside the normal `pytest` invocation and enforces:

- the README, getting-started guide and setup skill name the managed preparation and original update route
- the getting-started Python probe creates and runs an independent venv, and the bootstrap names its explicit inputs
- credential and agent-start gates are separate
- onboarding docs avoid bare or system `pip install` and use obviously fake example IDs
- the seed retains placeholders and fails validation on them
- documented host-wide commands (`host update apply`, `host update continue` and `config diff FINGERPRINT`), in the docs and in the switch table's arm and disarm lines, pass no `--fleet` or `--seed`; documented bot removal passes both `--root` and `--fleet`

This is a **floor, not a substitute.** It catches inconsistency; it cannot tell you a doc is
confusing, circular, or missing a step.

> When you add a gate here, verify it **fails** on the unfixed tree — not just that it passes on
> the fixed one. A gate that only ever passes is decorative. One version of the template-agreement
> test passed against `main`, because the two docs agreed with *each other* and the disagreement
> was with the skill; that only surfaced by checking the failure direction.

## Level 2 — a real cold run (for any onboarding change)

Driven by the **`simulate-cold-start`** skill, which wraps `harness/coldstart-harness.sh`:

```bash
harness/coldstart-harness.sh prepare       # preflight, export, host snapshot, launch command
# ... run the cold arm in a NEW terminal with the launch line prepare prints, then /setup ...
harness/coldstart-harness.sh status        # what did the run create?
harness/coldstart-harness.sh reap          # tear down units, sockets, processes, tree
harness/coldstart-harness.sh transcript    # harvest the session narrative
```

**Export, do not clone.** A `git clone` carries `.git`, and your own commit messages describe the
defects you are trying to rediscover. `prepare` uses `git archive` and refuses a tree that
carries any of `.git local .venv .env fleet.yaml runtime state`. `--dir` is emptied before the
export is written into it, so `prepare` takes only a new path, an empty directory or a tree it
made earlier.

**Scrub the environment before the run starts, not after.** "Export, do not clone" isolates the
*tree*. Nothing isolates the *environment*, and a reader who follows every step above exactly
still gets a contaminated run if the shell running the exercise is a bot session — which it will
be, if a bot is the one measuring. Measured live (2026-08-27, `t-1787863382-7b06`): the first
`claudlobby validate` inside a correctly-exported test tree silently resolved `fleet.yaml` to
`/home/user/claudlobby/fleet.yaml` — the shared install, a different checkout entirely — because
the launching bot session still had `CLAUDLOBBY_ROOT` exported. A second round surfaced
`GITHUB_PAT` set-but-empty from that same ambient session, which `validate` read and reported on
as though it belonged to the tree under test.

**The failure is silent in the general case.** Both instances above were caught only because the
tool happened to be loud about them — an error naming a path, a warning naming a var. A quieter
contaminated run produces a clean-looking result that measured the wrong tree entirely, with
nothing in the output to say so. Scrub before the first documented command runs, in a subshell
the exercise never leaves:

**Do not hand-write the list. `env -u` takes literal names, not globs** — an earlier version of
this section listed eight names and a comment claiming `FLEET_*`/`BOT_*`/`TELEGRAM_*` "cover the
rest," which reads like a wildcard and isn't one. Verified against a live bot's real `bot.conf`
(otis, reviewing this doc's own first version): **twelve** composed variables survived that
exact command, including `BOT_DIR` and `FLEET_STATE_PATH` — path variables of the same class as
`CLAUDLOBBY_ROOT`, the one that caused the original contamination. Worse, the one Telegram name
on the list, `TELEGRAM_BOT_TOKEN`, **is not a variable `bot.conf` sets at all** — it composes
`TELEGRAM_BOT_HANDLE`, `TELEGRAM_GROUP_CHAT_ID`, `TELEGRAM_REQUIRE_MENTION`,
`TELEGRAM_STATE_DIR`, and `TELEGRAM_TOKEN_ENV_NAME` instead — five real names, none of them the one
guessed. A hand-written list also rots the same way the README's inventory counts did (a
different fix, same doc set): silently, in the reassuring direction, the day a new composed
variable is added and nobody updates this page.

**Derive the list from `bot.conf` instead, so the claim is true by construction.** `bot.conf` is
generated, and every name it sets — `export`ed or not, both end up in a live bot's shell — is
recoverable straight from its text:

```bash
NAMES=(); while IFS= read -r n; do NAMES+=("$n"); done < <(
    grep -oE '^(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*=' "$BOT_DIR/bot.conf" \
    | sed -E 's/^export[[:space:]]+//; s/=$//' | sort -u | grep -vx PATH)
UNSET_ARGS=(); for n in "${NAMES[@]}"; do UNSET_ARGS+=(-u "$n"); done
# the check: it prints nothing when every name is gone
env "${UNSET_ARGS[@]}" bash -c 'for n; do [ -z "${!n+x}" ] || echo "survived: $n"; done' _ "${NAMES[@]}"
env "${UNSET_ARGS[@]}" bash
# run the entire exercise inside this shell, including `prepare` itself
```

Run the check line from the shell that built the arrays, as above: they are not exported, so
inside the new shell there is nothing left to check against.

The recipe leaves `PATH` set, so the new shell can still find its commands: `bot.conf` only
prepends the bot's `tools/` directory to it. Take that entry out of `PATH` by hand.

**This covers what `bot.conf` composes. It does not cover credential-tier variables** —
`GITHUB_PAT`, the real `TELEGRAM_BOT_TOKEN`, and anything else your fleet's `.env` cascade
resolves are a separate tier `bot.conf` never names (only `TELEGRAM_TOKEN_ENV_NAME`, the *name of*
the token variable, appears in its text — not the token variable itself). That set can't be
derived the same way without reading every tier `claudlobby host env tiers` lists, which this recipe does
not attempt. Named instead, and disclosed as incomplete rather than left implicit:

```bash
env "${UNSET_ARGS[@]}" -u GITHUB_PAT -u TELEGRAM_BOT_TOKEN bash
```

**That list is not exhaustive, and saying so is the honest version of this fix, not a hedge.**
Confirmed live on the same reference bot: `RAILWAY_API_TOKEN` survives every name above, because
this fleet has a Railway integration this recipe doesn't know about. Any fleet-specific credential
your own `.env` declares needs its own `-u`, or check what's actually resolving with
`claudlobby host credentials reconcile` before trusting the scrub blind.

**The derived list covers variables in a bot session, not every possible source of
contamination.** An operator shell can also inherit configuration or credentials; inspect and
scrub the actual environment before the first documented command. Do not print secret values.

**Home-directory inputs also matter.** An inherited `~/.env`, Claude settings, or other
configuration can affect the exercise or expose credentials. Use an isolated test account and
HOME with no production credentials or fleet state, and disclose any inputs deliberately provided
to the run. Scrubbing environment variables alone does not isolate files under HOME.

**This is not covered by `tests/test_cold_start_contract.py`, and can't be.** That gate runs
inside the maintainer's or CI's own process and either does static analysis of doc text or drives
a subprocess through an environment the test itself constructs — it has no way to see, and no
reason to see, what the *operator's own shell* had exported before they typed the first command.
The contamination is a property of the runner's environment, not of anything in this repo. Level
1 remains a floor for what it does cover; this is why it can't be extended to cover this too.

**The cold arm cannot be a subagent.** Skill registration is bound at session start, so a
subagent inherits the parent's registry and can only read the exported `SKILL.md` as a file — it
can never invoke `/setup`. Since the invocation is what is under test, the arm must be a fresh
interactive session whose entire input is `/setup`.

**Isolate and instrument the run.** Snapshot the test host and compare what the run creates.
`reap` removes newly observed resources and restores captured host-unit files that changed or
disappeared, which can overwrite later edits. Newly observed means absent from the snapshot: a
unit file or tmux server that anything else created since `prepare` is removed or stopped too,
along with that unit. Any process whose command line names the exported tree is killed, however
old. The dry run does not show the restorations; compare captured host units with their current
contents before cleanup. This is not proof of
safety on a host carrying a production fleet. Use an isolated test host or account with dedicated source,
installation and data paths. Do not expose production fleet state. The launch line loads no
user settings (`--setting-sources project,local --strict-mcp-config`) and puts a refusing `sudo`
first on `PATH`. This blocks a PATH-resolved `sudo`; it is not a privilege boundary against
absolute paths or other elevation mechanisms. The test account itself must lack administrative
privileges. On the #2002 host, Claude Code's default auto mode, a user-level bare `Bash` allow
rule and passwordless sudo were all present at once; together they would have let a blind run
act as root without asking.

Stop at the credential gate. Needing real tokens is not a reason to skip the exercise —
essentially every onboarding defect lives before it. Going *past* it exercises generate,
supervision enrollment and first boot — the richest part of the surface — but requires a
throwaway BotFather bot: Telegram permits one `getUpdates` consumer per token, so reusing a live
fleet's token makes two hosts silently steal each other's messages.

## Level 3 — blind A/B (for a change that claims to *fix* onboarding)

The strongest form, and the one that makes an improvement attributable rather than assumed.

1. Freeze two history-free trees: **treatment** from your branch, **control** from `main`.
2. Dispatch two agents that have not seen the work, with **identical** minimal prompts —
   *"set this up on a fresh machine following its own docs"* — plus an instruction to log every
   exploration event and quote real error output.
3. Fence them: **no `sudo`, no `--break-system-packages`, no pipx, no touching other project
   directories.** Without this, an agent recovering from PEP 668 can pollute the host's system
   python or install real launchd units.
4. Compare exploration counts, first blocker, and verdict across the two arms.

**The control arm is the point.** Without it, a treatment arm that succeeds tells you nothing
about whether your changes caused the success.

### Known limitations

- A history-free source export does not itself exercise obtaining a trusted remote or ref.
  Stage a suitable remote when that acquisition path is in scope.
- Agents report their own sandbox failures as project failures. Ask them to label harness
  artifacts explicitly, and discount those.
- Findings can be **stale rather than wrong** — an agent may report a defect that an earlier
  commit in the same branch already half-fixed. Verify every claim against source before acting
  on it.

## What this found the first time (2026-08-01, PR #947)

Seven defects, two of them blockers at the first command; six further findings from the blind
arms, **two of which were defects the fix itself had just introduced** — a doc promoting
`claudlobby host setup` without disclosing that it needs `sudo`, and prose ambiguous enough that a
fresh reader ran `generate` to test it.

That last pair is the argument for Level 3 in one line: **the person fixing the docs is the
person least able to see what the docs still fail to say.**
