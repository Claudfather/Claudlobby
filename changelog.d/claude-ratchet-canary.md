### Fixed — the root contract test counts the canary's own launcher calls

`tests/test_linux_root_contract.py` now lists `claudlobby/canary.py` with two command calls the scan cannot read. Both run the canary installation's own Claudlobby launcher: the canary's command runner, and the watchdog run, whose admitted argv must start with that launcher. Neither is a tool root installs. Main's ratchet test passes again.
