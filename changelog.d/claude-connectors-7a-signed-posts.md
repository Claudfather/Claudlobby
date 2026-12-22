### Added — a bot's GitHub posts say which bot wrote them (#3405)

A pull request, issue, comment or review a bot writes with `gh`, with `--body`, `--body-file` or the matching `gh api` endpoints, now ends in its name and role (`— Laura, reviewer`) and a hidden random ID. The Plane records each post under that ID before it is sent (the bot, its open tasks, the repository, the kind and the time, never the text) and its link afterwards; `claudlobby event show ev_…` with the ID's digits reads the record. An edit keeps the first author's signature. It is a label, not cryptographic proof.

- A new optional line on a bot, `role: reviewer`, sets the role. Without it a bot signs as "manager" or "worker".
- Every bot gets the composed `tools/gh` wrapper, with `tools/` first on its PATH, not only App bots. Each call keeps the login it used before. A declared tool named `gh` or `github-signature.json` gives way to the composer's file, and `config validate` warns about it (`tool-shadowed`). A declared tool with the name of a program on the computer now hides it, and `config validate` warns with the same slug, naming the program.
- The wrapper never stops a post. What it cannot read (an editor, a saved draft, an `--input` that is not JSON) goes out as `gh` was given it, and what it cannot sign (`--fill` without `--body`, `--edit-last`, a body too long to sign) goes out unsigned, with one line for the bot and the reason in `github_post_sent`. For a bot with `public_write_guard`, no list or an empty one does not stop the signature; a list that cannot be read does.
- Posts made with the GitHub server's tools are not signed yet: the attribution guardrail asks for the `[name]` prefix only there.

### Changed — the mention rule for `gh` lives in the bot's `tools/gh` (#1019)

The wrapper applies the mention rule to the text `gh` sends, read from the command, a file, standard input, `<(…)` or a FIFO: `issue` and `pr` create, comment, edit and review, a comment given to `close` or `reopen`, `pr merge` and `pr revert` messages, `release create` and `release edit`, `gh api` fields (`comments[][body]` too) and `--input` documents, and the strings of a GraphQL mutation. A mention goes out as `` `name` `` on every surface. `gh-mention-guard.sh` now serves only the GitHub server's tools, and its matcher in `system.yaml` says so. A mention is never a reason to refuse a command: a body file written in the same command, `--input -` and a path the shell builds are read as `gh` reads them. Each source is read once, and `gh` gets what was read, byte for byte when the rule changes nothing, from a private copy; the author's file is never changed.

### Changed — commits through a GitHub App carry the bot's name (#3405)

A commit a bot makes through its App is now authored by the bot's name with the App's noreply email. It was `<slug>[bot]` with the same email. GitHub still shows the App, and `git log` shows which bot it was. Commits outside the App keep the owner's name and email, and copies of git projects keep `<bot>@<fleet>.invalid`.
