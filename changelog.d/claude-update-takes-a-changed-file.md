### Fixed — a file changed right after an update was started no longer blocks it

When a file changed between the start of an update and its first stop, such as a key saved in an `.env`, the update refused, and only undoing the change helped. `host update apply` now closes that update and starts a new one from the files as they are. For an added team or bot, `host update continue` clears the start so that you can plan it again. `host update status` names the file, says that no bot was stopped, and gives both ways on.
