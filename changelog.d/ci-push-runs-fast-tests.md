### Changed — a push runs the fast tests and the slow ones that cover what changed

A pull request ran all 23,000 Linux tests on six machines at every push. Now it runs those of at most three seconds and the slower
ones whose files belong to the change, on three or four machines most of the time, and says how many it left out. Its check is called
`pull request tests (ubuntu-latest, py3.10)`: the name `supported (ubuntu-latest, py3.10)` stays for the runs of everything, on main
and in release runs. When main turns red, `find-merge.yml` runs the failed tests on each merge of the hour and names the one that did it.
