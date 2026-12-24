---
title: "Per-org git credential routing — outcome"
type: plan
status: completed
created: 2026-07-27
updated: 2026-12-22
---

# Per-org git credential routing — outcome

> **Status, audited 2026-12-22: ✅ COMPLETE.** Shipped in [#806](https://github.com/Claudfather/Claudlobby/pull/806); nothing left to build.

**Status:** shipped in [#806](https://github.com/Claudfather/Claudlobby/commit/c58e75810d634260048aa2525d6dc55b9bfe64fe). This is a compact record of the completed proposal. The [full prior record](https://github.com/Claudfather/Claudlobby/blob/b575ddd835b009a8d3872cffcc56b1494223211c/documentation/plans/2026-07-27-per-org-git-credential-routing.md) preserves the original defect, decision forks, corrections, verification and review-fix canary. Its Git blob is `4c487edeaa9b26c9ce468eb58b677595f8f14759`; its SHA-256 is `548738ec4789c5cee598fda88dad768fd84c49f3c39fa94adb88e74f1a8f8079`.

The defect was a push to a second GitHub organization using the first organization's credential: the operator's `gh` helper answered before the intended helper. A downstream fleet recorded a real denied push, an authenticated API permission probe, credential comparisons by hash prefix, and a successful push with the proposed config. Those are historical observations for that case, not proof of a current fleet's credentials.

The shipped decision composes a per-bot `.gitconfig` activated by `GIT_CONFIG_GLOBAL`, with fleet defaults merged with bot-specific organization-to-environment-variable names. Its ordering was material: include the operator config, reset the GitHub helper list, put the organization helpers before the generic `gh` fallback. The fallback is resolved at compose time and omitted when absent. `useHttpPath` forwards the path to helpers; the original draft's claim that it causes organization sections to match was corrected before merge. The design also hardcodes `x-access-token` as the GitHub PAT username rather than making it configurable (J3): GitHub ignores the username for PAT auth, so a field could hold only one useful value, and a non-GitHub remote would need it as a parameter. See the [current schema reference](../../fleet-yaml-schema.md) for the supported configuration, not the old proposal's examples.

The original record describes stub-helper tests of routing, host-scoped reset and organization path boundaries, plus a throwaway Linux fleet with fake HOME and stub `gh` for the review fixes. It separately reports the real push above and a historical full-suite result with a path-sensitive failure. These results are not a fresh validation of the present code or live fleet.

The later [GitHub App plan](../2026-08-19-github-app-installation-token-auth.md) extends the same composition seam with installation tokens. Per-org commit identity was a separate additive follow-on (#1301/#1302); it changes authorship, not credential selection. The current implementation parses declarations in `claudlobby/config.py` and composes the config in `claudlobby/composer.py`.
