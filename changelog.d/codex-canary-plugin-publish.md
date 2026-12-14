### Added — Required plugin checks before bot startup and fleet reload (#3432)

Installations enrolled for canary review now check required Claude plugins
against retained local releases. A mismatch stops startup or reload before
the bot can pick up a different release. Unenrolled installations keep
their existing marketplace updates.
