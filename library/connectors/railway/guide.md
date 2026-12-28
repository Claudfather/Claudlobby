# Railway


Railway hosts and deploys services. You reach it either through a Railway domain
skill or agent, or through the `railway` CLI.

**What you will need to do with it:**
- Check deploy health and service status
- Read and debug logs when a service crashes or errors
- Deploy or update a service

**How to do it:** use any Railway domain skill or agent you have available —
clauDNA ships `/claudna:railway`, so check your own skill list first. If none is
installed, use the `railway` CLI directly; everything above is reachable that
way.

**Gotchas:**
- **Two tokens, and the axis is SCOPE, not which workspace.** `RAILWAY_PERSONAL_TOKEN` is an ACCOUNT token: it answers `me` and reaches every workspace. `RAILWAY_PERSONAL_PROJECT_TOKEN` is a WORKSPACE token: it answers `projects` and **cannot** answer `me` — not a fault, a property of the kind. Reading the split as work-vs-personal is what led to a workspace token being probed with `me` and declared dead.
- **A rejected Railway token still returns HTTP 200.** The refusal rides in the body as a GraphQL `errors` entry. Anything checking only the status code will call a dead token healthy — measured on three tokens, every failure was a 200.
- `No linked project found` → run from the project directory or `railway link` first
- If Railway returns an auth or link error, report it verbatim — never fabricate deploy state
- A truthful "Railway auth broken, could not confirm deploy" beats a hallucinated status
