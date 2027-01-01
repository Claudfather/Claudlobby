### Changed — GitHub mention guard checks (#3070, #1019)

The Python tests exercise the real mention guard with local requests and files. They check rewrites, allowlisted handles, Telegram messages and file refusals without running the commands in those requests. This replaces the corresponding shell rehearsal.
