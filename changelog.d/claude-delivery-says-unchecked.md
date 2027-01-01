### Fixed — `host doctor` says which delivery checks it could not make, and keeps to its 20 seconds (#4144)

A repository without a local checkout, or whose pull requests GitHub did not list, counted as "fully checked" and the
delivery check passed. It now warns, counts the repository as partially checked and names each check that did not
finish and why, in the text and in `--json`. What the other checks found is still shown. A bulk lookup that the
single lookups make good stays a pass, and `--no-delivery` stays a skip.

The 20 seconds for all repositories together now hold for every command inside the check: each gets only the time
that is left, and none starts after it.
