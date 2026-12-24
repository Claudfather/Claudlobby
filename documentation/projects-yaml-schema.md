# projects.yaml — schema reference

`projects.yaml` is the third config tier — **WHAT the work is, and what
"done" requires per project** ([`system.yaml`](system-yaml-schema.md) = HOW
the platform runs, `fleet.yaml` = WHO the bots are). It is optional and sits beside
`fleet.yaml`: overlay mode `local/<fleet>/projects.yaml`, root mode
`<root>/projects.yaml`. Copy `projects.yaml.example` to get started.

Validated by `claudlobby config validate` (bad tiers, empty repos, unknown keys —
all with did-you-mean suggestions). Composed by the Git updater.

## It is the override, not the prerequisite

**A fleet without this file still gets a project registry.** When
`projects.yaml` is absent (or holds no projects), `claudlobby` derives one
project per repo any bot declares in `scope.repos`, at tier `review`, and
the composed table says so in a line above it. Everything downstream — the
`PROJECT_TIER_*` map, canonical task admission, the manager check-in's
assignment link — works against a derived registry exactly as it does
against a declared one.

A folder counts too. Each distinct folder that a bot mounts under the name
`project` (the folder approved for a `local-project` team) becomes one
project named after the folder, at tier `review`, with no repos. `project
show` reports the folder; no door joins work on it. So the lead of a team set
up from the website can admit work there without anyone writing this file. A
task in a folder project takes no `--repo`. `~` is expanded and the path is
normalised, so two spellings of one folder are one project. Repo keys are
claimed first, and a folder whose name is taken gets the next free number.
A git project counts as well. Each entry of a bot's `projects` list
(`fleet.yaml`, the `project-team` template) becomes one project under its own
name, at tier `review`. It keeps that name: a derived repo or folder key that
would take it gets the next free number instead, and a `github:` origin's
repository derives nothing more. `project show` reports its `origin`, its
`merge` setting and each bot's `copy` (`projects/<name>`).
The composed labels name what the registry came from: `scope.repos`,
`mounts.project`, `projects` or several.

Three rules govern the derivation, and each exists because the alternative
breaks a shipped door:

- **A declared file REPLACES the derivation wholesale — never a merge.** A
  fleet that declared one project and inherited three derived ones would have
  a closure ladder nobody can read from the manifest. List every project you
  want, not only the ones you are changing. The one exception is a git project
  that `fleet.yaml` `projects` declares: it stays in the registry beside a
  declared file (projects.yaml cannot write one, and the bots clone it
  regardless), at tier `review`. A declared entry with the same key adds its
  bar to that project: it keeps its title, tier and mission, and the git
  project is attached to it. `repos` may be empty for a key that `fleet.yaml`
  `projects:` names, and the entry then sets that project's bar.
- **Repo names are qualified to `org/repo`.** `scope.repos` is conventionally
  bare names beside a separate `scope.org`, while `repos:` here is
  `org/repo` — the same join key in two shapes. The derivation bridges them
  with `scope.org`, because the composed Repos column is read straight into
  `gh issue list --repo <owner/name>`. A bot with repos and no `org` keeps the
  bare value rather than having an owner invented for it.
- **A slug always starts with a letter.** A repo such as `30-day-abs` would
  slug to a key that the validator and `claudlobby/checkin_contract.py` reject, so such a key is prefixed (`p-`)
  rather than emitted broken or silently dropped.

Write this file when a project's real closure bar is **not** `review` — that
is the whole reason to declare one. `claudlobby host doctor`'s `goal-binding` rung
reports which of the two a fleet is running on.

## What composition emits

- **Every bot's `bot.conf`** gets the full repo→tier map:
  `PROJECT_TIER_<SLUG>` and `PROJECT_REPOS_<SLUG>` per project (slug = the
  project key upper-cased, `-`→`_`). Any sprint or autonomous-runner bot
  resolves a working repo's closure requirement locally — there is no "sprint owner".
- **Manager CLAUDE.md** gets a `## Projects` table (key, title, repos, tier,
  mission pointer). Workers rely on the env map, not prose (context budget).

## Fields

```yaml
projects:
  <project-key>:            # lowercase kebab-case [a-z][a-z0-9-]* — becomes the env slug
    title: <string>         # human label (defaults to the key)
    repos: [<org>/<repo>]   # REQUIRED, non-empty — the join key mapping work to this project
    mission_file: <path>    # optional; relative to this file's directory (stays out of git)
    validation:             # optional; what closing requires (default tier: review)
      tier: auto | human | preview | review   # alternatives, not levels
      preview:              # free-form details for the preview tier
        source: <string>    #   e.g. vercel — where preview links come from
        require_ack: <bool> #   hold the close until the operator acks in Telegram
        bypass_env: <NAME>  #   the variable holding the secret that passes the preview's deployment protection;
                            #   the bots whose scope.repos reach the project, or that keep its git copy,
                            #   declare it, so reconcile, doctor and the key check count it (#2489).
                            #   The name only: its value stays in a .env
      notes: <string>       # rationale, shown to reviewers of this config
```

## Validation tiers

**The tiers are alternatives, not levels.** Each row below states, in full, what
that tier requires before work in the project's repos may close. Nothing
carries over between rows: no tier includes another's requirement, in either
direction, and there is no ordering among them.

The consequence worth stating outright, because it fails toward *less*
verification and never announces itself: **`preview` does not include a
reviewer verdict.** Moving a project from `review` to `preview` **removes** the
code-review requirement — it does not add to it. Anyone scanning this table for
the strictest option is exactly the reader that sentence is for.

Listed alphabetically, so that row order teaches nothing:

| Tier | What this tier requires, in full | Reviewer verdict required? |
|---|---|---|
| `auto` | CI is green | **no** |
| `human` | the operator explicitly approved | **no** |
| `preview` | a preview link was posted to Telegram **and** the operator acked | **no** |
| `review` | a reviewer verdict marker approves | **yes** |

`review` is the tier used when `validation.tier` is omitted. That is a default,
not a midpoint.

A repo claimed by two projects draws a validator warning — tier resolution
would be ambiguous. *(Planned, ships with the closure gates — goal-aware-fleet
plan P6:)* a repo matching no project resolves to the fleet default tier,
loudly (`tier:default(<tier>)` in the terminal report).

## Reserved

`metrics:` is reserved for the metrics plan and is **not** part of the v1
schema — declaring it is ignored with a validator warning. See the commented
block in `projects.yaml.example` for the intended shape.
