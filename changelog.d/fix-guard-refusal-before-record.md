### Changed — a guard prints its refusal before it records it

`credential-echo-guard`, `signal-guard` and `vault-git-guard` print the refusal first and record it second. Each loads `lib-common.sh` in a subshell at every place it loads it, as `heavy-slot-guard` and `public-write-guard` already do. An allowed command loads nothing more than before.
