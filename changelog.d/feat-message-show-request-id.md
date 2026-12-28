### Added — `message show` names the request a message was sent with

The bot that sent a message, and an operator, now see the request ID of the send in `message show`: a second line, `request <UUID>`, above the body, and `data.message.request_id` with `--json`. Where no request is recorded the line reads `request -` and the key is null. A bot that only received the message sees neither.
