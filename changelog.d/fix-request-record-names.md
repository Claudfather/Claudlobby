### Changed — a request's record names the recipient, not the way to its window

`claudlobby request show` answers a bot with who sent the request, who its recipient is and who leads the team, no
longer with the folder, the tmux socket and the tmux session of the recipient and the lead. For a message sent through
a connected session, the `provenance` a bot reads has no `account`. What was recorded, proven and transmitted reads as
before, and so does the operator's answer.
