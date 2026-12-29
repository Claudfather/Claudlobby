### Fixed — the overview counts a dispatch as lost to a restart only when the watchdog does (#4139)

`/api/overview` counted every older dispatch past its deadline whose bot had restarted since. The watchdog leaves out one that is past its age limit (24 hours by default) or whose bot reported progress a moment ago, so the overview could ask a person to look into work that the watchdog had already let go. The count now follows the watchdog's own rules and limits, and compares moments, not the text of two dates. It is still unknown, with a reason, where a bot's folder can't be opened.
