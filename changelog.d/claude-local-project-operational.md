### Changed — the local-project team template is a normal operational team

`examples/teams/local-project/fleet.yaml`, which browser first-team setup uses, was a locked-down first run. It now works like other operational teams on a local project folder, with no repository connection required:

- System guardrails, protocols and skills are on (the `system_defaults: false` block is gone). Every bot also lists `no-push-main`, and keeps `task-scoped-effects`, `no-destructive-git`, `pii-protection`, `no-fabrication` and `confirm-before-send`; `claudlobby-dev-in-projects` arrives with the system defaults.
- Every bot gets the `report-back`, `worker-lifecycle` and `context-management` protocols. The lead adds `dispatch` and `fleet-observability` and the `dispatch` skill.
- `manager-checkin` is enrolled, and `task-recheck`, `creds-check`, `data-sweep` and `session-export` follow the system defaults (on). `reload-fleet` stays off because this team manages no plugins, and `weekly-worker-restart` stays off as for every fleet. The lead's check-in costs one model turn per idle beat.
- The `Agent`, `WebFetch` and `WebSearch` denies are removed. The reviewer keeps its `Edit`, `Write` and `NotebookEdit` denies.
- The lead takes `orchestration` and the reviewer `code-review`, each with `local-project`. The engineer keeps only `local-project`: `software-engineering` composes blanket `Bash`, `Edit` and `Write` allows, which would lift edits out of the approved folder.
- `library/expertise/local-project.md` and the missions no longer forbid remote repositories, package installs, outside messages or extra agents. Bots plan, delegate, edit inside the folder, install the project's dependencies, run its tests, review and use local Git; they push, open pull requests or message outside people only where the project already has that connection. They ask the owner first, through the core task permission flow, before merging into or pushing to the main branch, deploying, new spending or deleting data, and show the owner any outside message before it is sent. The lead's intake rules for the website flow are unchanged.
- Default plugins stay off: setup installs none into the selected Claude profile, so `verify-existing` would refuse every bot start, and `manage` checks `~/.claude` rather than the selected profile.

Teams already set up from the template keep their own `fleet.yaml`; nothing changes for them until an operator edits it.
