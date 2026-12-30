---
title: Git identity — no overrides
description: Always use global git config; never pass --author or set local user.email
---

# Git identity — no overrides

Always let git pick up the global identity automatically. Do NOT pass `--author=` on `git commit`, and do NOT set a local `user.email` in any repo's `.git/config`.

The rule is about WHO sets identity, not which one. The composed global config decides, per repository; the agent never does. It carries one of:

- **Through a GitHub App:** your name with the App's noreply email (`<id>+<slug>[bot]@users.noreply.github.com`). The email maps to the App's real GitHub account, so GitHub shows the App, and the log shows which bot it was. Only HAND-INVENTED emails map to no account.
- **In your copy of a git project:** your name and `<bot>@<fleet>.invalid`.
- **Everywhere else:** the operator's name and email.

On every commit, just run `git commit -m "..."` with no `--author` flag. If you see an existing local override in a repo, remove it.
