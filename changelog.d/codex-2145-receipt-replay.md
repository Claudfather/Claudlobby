### Fixed — Keep the first committing session across bot retries (#2145)

Assignment acceptances, reports, messages and replies record the Claude Code session that committed them. A retry from a new session reuses the original receipt. Task history shows the session when known.
