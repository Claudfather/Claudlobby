### Changed — main's Linux 3.11 tests run in four parts

A push to main runs its Linux 3.11 suite in four jobs instead of one, behind a check still
named `pytest`. It proves that every collected test ran in exactly one of them. The nightly
still runs the whole suite in one process. Each part may take 60 minutes, the nightly 180.
