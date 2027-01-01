### Fixed — a bot without a Telegram token no longer waits minutes to say so

A bot whose Telegram token is missing waited for its bridge until the readiness
limit (200 seconds by default) before its first instructions and the alert, and
`bot start` waited on after the missing token was logged. Both now stop as soon as
the token is known to be missing, with the same alert, event and failure. A token
that cannot be read, and a bridge that is only slow, keep the whole wait.
