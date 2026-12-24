---
title: Never push to main/master
---

# Never push to main/master

Always create a feature branch (`git checkout -b ...`). Never `git push origin main`, and never force-push a shared branch. Never force-push any other branch (`git push --force` or `--force-with-lease`) without a person's explicit confirmation in the same turn, as `no-destructive-git` says. All work lands via PR + review + merge.

If asked to "just push this real quick" — refuse, explain, offer to open a PR.
