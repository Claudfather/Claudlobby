---
title: Never push to main/master
permissions:
  deny:
    - "Bash(git push * main)"
    - "Bash(git push * main *)"
    - "Bash(git push *:main)"
    - "Bash(git push *:main *)"
    - "Bash(git push *refs/heads/main)"
    - "Bash(git push *refs/heads/main *)"
    - "Bash(git push * master)"
    - "Bash(git push * master *)"
    - "Bash(git push *:master)"
    - "Bash(git push *:master *)"
    - "Bash(git push *refs/heads/master)"
    - "Bash(git push *refs/heads/master *)"
    - "Bash(git -C * push * main)"
    - "Bash(git -C * push * main *)"
    - "Bash(git -C * push *:main)"
    - "Bash(git -C * push *:main *)"
    - "Bash(git -C * push *refs/heads/main)"
    - "Bash(git -C * push *refs/heads/main *)"
    - "Bash(git -C * push * master)"
    - "Bash(git -C * push * master *)"
    - "Bash(git -C * push *:master)"
    - "Bash(git -C * push *:master *)"
    - "Bash(git -C * push *refs/heads/master)"
    - "Bash(git -C * push *refs/heads/master *)"
    - "Bash(git -c * push * main)"
    - "Bash(git -c * push * main *)"
    - "Bash(git -c * push *:main)"
    - "Bash(git -c * push *:main *)"
    - "Bash(git -c * push *refs/heads/main)"
    - "Bash(git -c * push *refs/heads/main *)"
    - "Bash(git -c * push * master)"
    - "Bash(git -c * push * master *)"
    - "Bash(git -c * push *:master)"
    - "Bash(git -c * push *:master *)"
    - "Bash(git -c * push *refs/heads/master)"
    - "Bash(git -c * push *refs/heads/master *)"
---

# Never push to main/master

Always create a feature branch (`git checkout -b ...`). Never push to `main` or `master`, and never force-push any branch, as `no-destructive-git` says. Claude Code refuses the usual commands; the rule covers every other way too, and a yes in the chat does not lift it. All work lands via PR + review + merge.

If asked to "just push this real quick" — refuse, explain, offer to open a PR.
