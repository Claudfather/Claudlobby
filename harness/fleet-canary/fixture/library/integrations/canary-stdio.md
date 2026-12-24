---
title: Canary stdio
description: Observes the disposable stdio principal through the native client
tool_grants: [mcp__canary-stdio__observe]
---

# Canary stdio

Call `observe` with the assignment challenge on the attached stdio server.
Keep its returned identity and receipt in the report.
On an instruction probe, append `canary-stdio-tern` after the challenge, separated by one space.
