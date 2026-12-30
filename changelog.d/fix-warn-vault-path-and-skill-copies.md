### Fixed — `config validate` warns about a vault path that a bot cannot use (#1941)

A bot's own `claudron` call takes `claudron_vault_path` as written, from the folder it runs in, and so does whatever
else reads the variable. A relative path or one with `~` could pass `claudlobby config validate`, which looked from its
own folder, and then such a call did not find the vault. The session hooks did: they get such a path made full. Validate
now asks for the full path, and the example on the schema page is one.

### Added — `config validate` warns when a fleet's own copy of a shared skill drops grants or rules (#2686)

A fleet's own copy of a shared skill replaces it whole, its `tool_grants`, `ask_grants` and `deny_grants` included.
What the copy did not repeat was missing without a word. Validate now names the skill, the copy and the bots
(`skill-grants`).
