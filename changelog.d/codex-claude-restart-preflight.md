### Fixed — Keep bots running when Claude needs setup or workspace trust (#4392)

Rolling restarts and updates now check the affected accounts before stopping bots. If an answer is missing, the command names a bot that needs attention and tries to send one alert explaining what to do.
