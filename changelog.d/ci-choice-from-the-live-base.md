### Fixed — a pull request's tests are chosen from its own changes when GitHub tests it on an old base

GitHub can go on merging a pull request into a base weeks old, even after the pull request has taken in the newest main.
Everything merged to main since then also counted as its change: for one with 17 changed files, 1,677 did. Choosing the tests
ran into its five-minute limit, so every test ran and the check was red. The change is now measured from where it leaves
the base branch as that is now, as the changelog check does.
