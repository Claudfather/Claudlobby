### Changed — an installation prepared with a fixed commit can take the next tested version

When an installation of Claudlobby's own repository was prepared with one of `main`'s own commits, `claudlobby update` and `host update apply` without a commit now move it to the newest version that passed every test. Before, it stayed until somebody named a later commit, and `host update apply` without a commit never moved it. Nothing moves by itself: to stay on one version, don't run the two, or name the commit.
