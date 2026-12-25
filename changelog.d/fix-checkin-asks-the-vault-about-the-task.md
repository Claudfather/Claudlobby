### Changed — the check-in asks the vault once, about the task it is about to choose

It asked for each project by name at every check-in. It now asks once, before a
dispatch, with two to four words about that task, and only on a fleet wired to a
vault. `knowledge_hits` counts the notes that one lookup returned, and is `null`
when the vault was not asked.
