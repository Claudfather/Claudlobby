### Fixed — `config validate` warns about a vault path that a bot cannot use (#1941)

A bot takes `claudron_vault_path` as written, from the folder it runs in. A relative path or one with `~` could pass
`claudlobby config validate`, which looked from its own folder, and then no bot found the vault. Validate now asks for
the full path, and the example on the schema page is one.

### Added — `config validate` warns when a fleet's own copy of a shared skill drops grants or rules (#2686)

A fleet's own copy of a shared skill replaces it whole, its `tool_grants`, `ask_grants` and `deny_grants` included.
What the copy did not repeat was missing without a word. Validate now names the skill, the copy and the bots
(`skill-grants`).
