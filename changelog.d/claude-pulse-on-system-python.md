### Fixed — A bot's waiting question reaches Telegram on a Mac set up by hand

- On a Mac with an Apple chip that you set up yourself, the check that tells you on Telegram about a bot's waiting question can run with Apple's own Python, even with a newer one from Homebrew beside it. It couldn't read the questions there, and sent an alert that it can't read them instead. The question comes now.
