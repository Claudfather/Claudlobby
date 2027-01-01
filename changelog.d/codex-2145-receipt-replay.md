### Fixed — Keep the first committing session across bot retries (#2145)

Assignment deliveries and acceptances, reports, messages, team openings and replies record the Claude Code session that committed them. A retry from a new session reuses the original receipt. Task history shows the session when known.
