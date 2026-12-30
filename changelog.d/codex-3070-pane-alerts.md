### Changed — check held input and unreadable panes in the offline canary (#3070)

The watchdog test now checks that a held draft keeps its pending reload
without receiving keystrokes. Together with the manager and worker canary
scenarios, it replaces the two shell rehearsals for these alerts (#2070, #997).
