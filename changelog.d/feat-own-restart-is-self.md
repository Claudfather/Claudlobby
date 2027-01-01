### Changed — a bot's own restart is recorded as `self`

When a bot restarts itself with `bot restart`, its `bot_session_started` and `bot_restarted` rows now have the cause `self`. Before, both read `operator`, like a restart that a person or a lead asked for, and rows recorded before this change keep that word. A rolling or weekly restart keeps its own word, also when the bot that runs it is one of those it restarts. A start with `self` begins the count of cut-off starts (`start_cut_off`) anew, as the other ordered starts do.
