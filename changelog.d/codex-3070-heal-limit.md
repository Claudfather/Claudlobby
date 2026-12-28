### Changed — watchdog tests exercise the bridge restart limit (#453, #3070)

The existing keepalive fixture now checks a dark bridge on a private tmux pane. It records two restart requests, one escalation and no further restart. Disabled healing and a missing token each prevent a restart. This retires the duplicate shell scenario.
