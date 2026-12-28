### Fixed — two teams with a bot of the same name no longer share its alerts (#1089)

All teams of a computer keep the pulse's small files in one folder, and the files about one bot were named after the bot alone. So two teams with a bot of the same name used the same files: when one team's alert ended, the other team's, still open, was sent again, and an open alert about one team's manager kept the same alert about the other team's manager out of the alert chat. The files now have the team in front of the bot, as the pulse's newer files have.

When an alert is sent, and how often, stays the same. After the update that brings this change there is one round of repeats, because the pulse starts with new files:

- Each alert that is still open is sent once more. That includes the word about a turn that ended on an error and the reminder about a bot that was stopped long ago.
- Each assignment that is still orphaned is recorded once more.
- The time a screen has stood still, and the time unsaved work has not changed, are counted from the first sweep after the update.

The old files stay where they are. Nothing reads or removes them.
