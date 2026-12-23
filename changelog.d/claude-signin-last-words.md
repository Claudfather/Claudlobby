### Fixed — a bot stopped on purpose, or refused by Claude, is no longer described as something else

- `claudlobby bot list` says `stopped` for a bot that was stopped on purpose, where it said `down`. It says `unknown` when the stop record can't be trusted.
- After Claude refused a bot's sign-in, the recovery prompt says so. It said that a restart had cut off the bot's last turn, and so did the alert when the prompt could not be sent.
- The overview says "can't tell" for the lost dispatches of a bot whose `data` folder can't be opened, where it counted none.
