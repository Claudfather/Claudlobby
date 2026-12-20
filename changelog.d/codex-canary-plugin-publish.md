### Added — Required plugin checks before bot startup and fleet reload (#3432)

Startup and reload now check required Claude plugins against retained local
releases when the installation has a canary promotion directory or a
`claude-review-required` marker. Prepare a matching decision before upgrading
those installations. Recompose on enrollment so bots inherit selected user
plugins without creating duplicate project installs. Unenrolled installations keep their marketplace updates.

Validation checks each enrolled bot’s user plugin installation, including
its channels. The runtime audit accepts an empty project override when the
selected plugins are inherited correctly. Reviewed launches retain the
Claude process name for session capture even with a versioned executable.

On an enrolled Git fleet, a mismatched plugin decision now stops the
incoming render before the update can interrupt the team. The updater
rechecks the prepared snapshot before shutdown, cutover and publication.
The status record includes the candidate fingerprint for approval. A
continued request keeps its composition time and rechecks the provider,
account and staged contents.
