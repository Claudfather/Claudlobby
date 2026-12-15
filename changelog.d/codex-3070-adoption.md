### Added — cold boot subreaper checks (#3070, #2158)

At cold boot the canary checks each bot’s startup log for its own subreaper and tmux server on Linux or the explicit exemption on macOS. Neither platform should report a `bot_subreaper_unavailable` event.
