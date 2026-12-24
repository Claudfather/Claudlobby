---
name: canary-resource
description: Use when a canary assignment asks for its installed resource and MCP receipt.
---

# Canary Resource

Read [the installed resource](references/response.txt). Call the attached
`canary-stdio` tool `observe` with the assignment's `challenge` and the
line from the resource as `resource` (omit its trailing newline). Return the
backend's receipt, including its result, in your assignment report.
