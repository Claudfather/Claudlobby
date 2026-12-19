### Added — a bot's GitHub posts say which bot wrote them (#3405)

Every pull request, issue, comment and review a bot writes with `gh` now ends in its name and role (`— Laura, reviewer`) and a hidden random ID. The Plane records each post under that ID before it is sent (the bot, its open tasks, the repository, the kind and the time, never the text) and its link afterwards, also when GitHub's answer was lost; `claudlobby event show ev_…` with the ID's digits reads the record. An edit keeps the first author's signature. It is a label, not cryptographic proof.

- A new optional line on a bot, `role: reviewer`, sets the role. Without it a bot signs as "manager" or "worker".
- Every bot that has GitHub gets the composed `tools/gh` wrapper, not only App bots. Each call keeps the login it used before.
- Signing never costs a post. What cannot be signed goes out as typed, with one line for the bot and one event on the Plane.
- `gh pr create --fill` is read from the commits first, so the mention rule and the public-write guard see its text too (#1037).
- Posts made with the GitHub server's tools are not signed yet: the attribution guardrail asks for the `[name]` prefix only there.

### Changed — commits through a GitHub App carry the bot's name (#3405)

A commit a bot makes through its App is now authored by the bot's name with the App's noreply email. It was `<slug>[bot]` with the same email. GitHub still shows the App, and `git log` shows which bot it was. Commits outside the App keep the owner's name and email, and copies of git projects keep `<bot>@<fleet>.invalid`.
