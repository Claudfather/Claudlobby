### Fixed — The key check no longer reports a working Railway key as lacking rights

Every request of the key check now carries the client name `key-check`. Railway's edge refuses Python's default name with a 403 before its API reads the key, and the check took that 403 for the provider's word. A 403 whose body is not JSON now reads as no answer, so it neither opens nor ends a problem. (#3588)
