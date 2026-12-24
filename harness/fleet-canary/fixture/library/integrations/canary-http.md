---
title: Canary HTTP
description: Observes the disposable HTTP principal for each equipped instance
tool_grants: [mcp__canary-http__observe]
---

# Canary HTTP

Call `observe` with the assignment challenge on each equipped HTTP instance.
Keep its returned identity and receipt in the report.
On an instruction probe, append `canary-http-swift` after the challenge, separated by one space.
