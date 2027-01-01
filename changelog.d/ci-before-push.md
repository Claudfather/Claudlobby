### Added — one command to run before every push

`python3 bin/test-local.py --push` finds in under two minutes most of what GitHub would refuse: the
changelog note and its name, an address or key in the added lines, the pinned lists, and broken quick
tests of the changed files. It names what it leaves out. On 22 December, 144 GitHub runs failed, and most
of the failed test runs that a branch caused itself would have shown up this way first.

Throwaway and measuring branches now have a rule, so that their results no longer arrive as failed runs.
