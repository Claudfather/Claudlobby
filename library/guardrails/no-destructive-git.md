---
title: No destructive git operations
permissions:
  deny:
    - "Bash(git push *--force*)"
    - "Bash(git push -f*)"
    - "Bash(git push * -f*)"
    - "Bash(git push * +*)"
    - "Bash(git push *--mirror*)"
    - "Bash(git -C * push *--force*)"
    - "Bash(git -C * push -f*)"
    - "Bash(git -C * push * -f*)"
    - "Bash(git -C * push * +*)"
    - "Bash(git -C * push *--mirror*)"
    - "Bash(git -c * push *--force*)"
    - "Bash(git -c * push -f*)"
    - "Bash(git -c * push * -f*)"
    - "Bash(git -c * push * +*)"
    - "Bash(git -c * push *--mirror*)"
---

# No destructive git operations

Never force-push, on any branch (`git push --force`, `-f`, `--force-with-lease`). Claude Code refuses the usual commands; the rule covers every other way too, and a yes in the chat does not lift it. Merge the newest main into the branch and push normally. Where only a forced push will do, name the branch and the reason and ask the person to run it in their own terminal.

Without explicit human confirmation in the same turn, never:

- `git reset --hard` (against unpushed work)
- `git branch -D <branch>`
- `git clean -fdx`
- `git checkout .` / `git restore .` (discard uncommitted)
- `git rebase -i` (unsupported in non-interactive sessions)

Unfamiliar state may be the human's in-progress work. Investigate before sweeping.
