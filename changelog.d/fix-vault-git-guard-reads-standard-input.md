### Changed — `vault-git-guard` hands the command to its script on standard input

`vault-git-decide.py` reads the command from standard input and no longer takes `--command`. `vault-git-guard`, `credential-echo-guard` and `signal-guard` give `jq` the text of a refusal the same way, and `gh-mention-guard` its rewritten text. The record of a refusal by `vault-git-guard` holds the first 2,000 characters of its detail. When its answer cannot be built, each of the four leaves a breadcrumb, as for its other failures. No decision rule or message changes.
