### Changed — the watchdog and a bot's start check their installation with one start of the CLI (#907)

Before a bot's watchdog does anything, it makes sure that it belongs to the installed version and that no update is
under way. For that it started the installed CLI three times, every minute for every bot: to check and take a lock, to
ask for the path of the runtime's Python, and to give the lock back. The first start now checks that Python too, and
the script gives the lock back itself. A bot's start does the same. A missing Python still stops both.
