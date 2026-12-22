### Fixed — a cancelled test run no longer reads as a failed one

When a newer push, a merge or a person cancelled a pull request's test run, its
summary checks (`supported (…)` and `harness`) still ran and read "failure". They
now read "cancelled", which is not a pass either. A group that fails or runs out of
time still fails them.
