### Added — Required plugin checks before bot startup and fleet reload (#3432)

Startup and reload now check required Claude plugins against retained local
releases when the installation has a canary promotion directory or a
`claude-review-required` marker. Prepare a matching decision before upgrading
those installations. Unenrolled installations keep their marketplace updates.
