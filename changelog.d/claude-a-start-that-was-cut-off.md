### Fixed — a team's start that was cut off can be started again

- A first team's start that was cut off before anything of it ran no longer stands in the way. The setup state says so
  in one line, and the next start clears the old one and shows a new card.
- A start that was cut off later, because the computer restarted or its update was ended, now reads `failed` instead of
  `launching` without an end. It goes on by its request with `host update continue --expected-request`.
- When the person had changed the new team's file meanwhile, "Start again" (`again` in the team run) starts the team.
  The changed file stays where it is, and the card names the place (`kept_file`).
