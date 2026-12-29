### Changed — the nightly tests nothing when main's newest commit has already passed

A nightly tested main's newest commit again when its pass was more than 12 hours old, also when nothing had been merged since. It now ends after its check, as a release run already did.
