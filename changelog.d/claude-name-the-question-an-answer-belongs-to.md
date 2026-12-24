### Added — a room says which message carries a person's answer

When a person answers a bot's question, the answer goes to the bot as a message, and a room showed that message as if the person had written it besides. Each message a room reads now has `answers_question`: the ID of the question whose answer it carries, so a screen can show the two as one. It is null on every other message, and whenever the records don't prove it.
