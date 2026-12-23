### Changed — a guard passes its input on through a pipe

`credential-echo-guard`, `signal-guard`, `vault-git-guard`, `heavy-slot-guard`, `public-write-guard` and `gh-mention-guard` give `jq` and their Python scripts their standard input through a pipe, and act on that command's own exit status. `credential-echo-guard` and `signal-guard` split the finished verdict in the shell, as `vault-git-guard` already does, and strip the quotes of a payload of over 1,000 characters with one `tr` or `sed`. No decision rule, message or exit code changes.
