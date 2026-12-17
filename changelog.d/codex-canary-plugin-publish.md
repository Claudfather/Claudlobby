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
