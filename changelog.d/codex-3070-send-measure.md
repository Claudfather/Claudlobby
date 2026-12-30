### Changed — pane send measurement (#3070, #1493, #1876)

The send-size probe now builds payloads, measures received bytes and summarizes trials in Python. Each trial starts a fresh receiver to avoid the logged-out resend prompt. A sender refusal before typing stops the run, so it cannot count as message loss. Equal-frequency paste patterns now report the first observed pattern.
