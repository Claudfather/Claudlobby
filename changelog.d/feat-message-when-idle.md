### Added — a message can wait until the other bot is free (#3578)

`message send` and `message reply` take `--when-idle [MINUTES]`. A message sent to a bot in the middle of a turn, or with
text in its input box, no longer has to be sent again by hand: the command returns at once with `delivery=held`, and the
framework types the message once the bot is between turns with an empty input box. It goes in once, behind older messages that
wait for the same bot, and still goes in after a restart or an update. It waits 120 minutes, or as many as the sender names, up
to 1440. When it does not go in, because the time was up or the bot was stopped on purpose, the text goes at once and the
sender gets a message that says why. A sender that cannot be reached is tried again for a day. `message receipt`,
`request show` and the owner's page say that a message waits.

A send without the option stays as it is, and goes in before the messages that wait. The option is for bots; a person's send
refuses it.
