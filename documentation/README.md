# Documentation

Project documentation for claudlobby. Each subdirectory has a specific purpose:

- `getting-started.md` — Managed installation and first-fleet walkthrough (entry point for new users)
- `system-yaml-schema.md` — Every config field in system.yaml
- `fleet-yaml-schema.md` — Every config field in fleet.yaml
- `projects-yaml-schema.md` — Every config field in projects.yaml
- `architecture/` — System design, data flow, component relationships
- `runbooks/` — Operational procedures (deploy, setup, maintenance)
- `examples/` — Reference config files linked from runbooks (e.g. a GitHub branch-protection ruleset JSON)
- `guides/` — Conceptual walkthroughs and diagnostic guides (decision trees, feature deep-dives) — distinct from the step-by-step procedures in `runbooks/`
- `decisions/` — Architecture Decision Records (ADRs)
- `plans/` — Hand-authored implementation plans, one per PR/feature, dated filenames, `type: plan` frontmatter with a `status` (draft/approved/completed)
- `planning/` — Dated session output from the `/claudna:audit` lens skills (`tech_debt/`, `security/`, `access-paths/`, `phases/`, `product-vision/`, `investigations/` subdirs) — machine-generated remediation plans, not hand-authored
- `baselines/` — [Runtime observation procedures](baselines/runtime-observations.md) and Mac measurements of [synthetic hook costs](baselines/runtime-canary-macos-2026-12-12.md), [ten minutes of watchdog coverage](baselines/runtime-watchdog-macos-2026-12-13.md) and [one hour plus recorded hook costs](baselines/runtime-macos-2026-12-14.md). Gates such as `naked-bot-observe.py --baseline` consume recorded JSON snapshots.
- `screenshots/` — Issue/PR reference images (committed on asset branches for private repos)
- `integrations/` — External service integration guides
- `specs/` — Reserved for system specifications
- `testing/` — Testing procedures and native evidence
- `archive/` — Archived documentation, such as the older changelog entries; `plans/archive/` retains archived plans where present

Top-level files are general guides. Categorized content goes in subdirectories.
