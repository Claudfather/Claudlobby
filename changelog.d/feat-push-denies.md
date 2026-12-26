### Added — a push to `main` or `master` and a forced push are refused before they run (#3577, #887)

The default guardrails `no-push-main` and `no-destructive-git` now carry deny rules, so every bot's Claude Code refuses these pushes, also after a yes in the chat. A team that set `system_defaults.guardrails: false` has the rules only when it lists the pages. A person who needs one runs it in their own terminal. Update a branch by merging the newest main into it. A team that needs such a push can put a page of the same name without the rules into its own library.
