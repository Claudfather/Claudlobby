### Changed — `host update apply` without a commit takes only a version that passed every test

It took main's newest version, which has had only the Linux tests. Now it takes the newest one that also passed on macOS
and says which one that is. When nothing newer has passed, it keeps your version, says why and still takes in edited
settings. A full commit is taken as before, and so is the newest version of a fork or a local folder, which has no test
results: the terminal says that it was not checked. The daily notice of a computer that is behind names the newest
version that passed, no longer main's newest, and is quiet while nothing newer has passed.
