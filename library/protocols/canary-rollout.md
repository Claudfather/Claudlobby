---
title: Canary Rollout
description: Manager protocol — by default, validate a framework change in an independent canary root before the production host update.
---

# Canary Rollout

Judgment call in one line: would a bad version of this change hurt more than one running bot at once? Yes → canary. No → ship it. The pre-merge gate is mandatory for every runtime change.

Before a change to the framework itself (claudlobby, clauDNA, claudron) goes live fleet-wide, and before you set up a canary, read `.claude/skills/fleet-ops/canary-rollout.md`. Until you have read it, the change does not go live. Never share a production bot directory or token.
