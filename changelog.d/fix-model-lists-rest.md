### Fixed — the guide names Claude Code's own autocompact window as it is now, and `auto` covers Mythos 5.2

Since version 2.1.334, Claude Code's own window is 400,000 tokens on its current models with a native 1M window. The guide to `fleet.yaml` and the `fleet-ops` skill's page on context still said 1M. The guide now also says that the default of `700000` is larger than that window. With `auto_compact_window: auto`, a bot's settings now name `claude-mythos-5-2` too. With a number, the default included, nothing changes. (#4260)
