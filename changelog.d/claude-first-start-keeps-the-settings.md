### Fixed — A new computer can take its first update

A computer's settings are recorded as its first team is set up, before any bot has started. The first start of a bot then
answers two of Claude's own questions in the account's `settings.json`, and since the last change to updates that counted
as somebody's edit of the account. So the first update of a new computer was refused, and `claudlobby config apply` could
only be declined there. Now those two answers count as given from the beginning. Any other change to that file, such as a
permission or a plugin, is still named and stops the update as before.
