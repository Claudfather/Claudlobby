### Added — the check before a push can run by itself

`python3 bin/push-hook.py install` makes git run `test-local.py --push` before each push of a Claudlobby clone, and
`remove` takes it away. Nothing installs it for you. It refuses a push only for something the pushed commit does wrong;
a fault `main` has too, a check that broke, or one that ran out of time or disk is said and lets the push through.
`git push --no-verify` skips it. It leaves another `pre-push` hook alone.
