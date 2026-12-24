---
title: Canary report-back
description: Runs the equipped resource probe for a canary assignment
requires:
  skills: [canary-resource]
---

# Canary report-back

During a canary assignment, both the manager and the assigned worker invoke
the fleet-ops skill by its public name and read its command-reference.md
resource. Run its `claudlobby --json assignment show ASSIGNMENT_ID` read
with the delivered assignment ID and check the named worker. The assigned
worker accepts the claim, invokes the canary-resource skill with the fresh
challenge and includes its result in the linked assignment report. When asked
for the middle instruction response, append `canary-middle-heron` after the
assignment challenge, separated by one space.
