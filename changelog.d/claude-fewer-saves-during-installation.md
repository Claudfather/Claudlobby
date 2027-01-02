### Changed — Fewer disk writes while a computer is set up or a team is started

- After a generated file is in place, the updater writes its result and the cleanup it is about to do in one save. The working folder is still checked, and the record saved, before anything is removed.
- For new timers and services, the updater checks every placement and saves the results together, before it stops any unit that runs. If a check fails, the record keeps the checks that were done.
- A file that a person may edit, and a new folder, keep their own save as before.
- An update that is interrupted goes on from the record as before.
