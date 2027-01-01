### Changed — both push guardrails cover a forced push to any branch

`no-push-main` forbade a forced push only "to a shared branch". It still never allows one there, and it now also forbids
one to any other branch without a person's explicit confirmation in the same turn, as `no-destructive-git` does. Two
plans, the runtime-neutral observability plan and its P2 plan, now say that whichever piece lands second merges `main` in
and pushes normally, instead of rebasing.
