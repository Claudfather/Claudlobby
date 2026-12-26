### Changed — an alert that comes again says how often it came and how long the problem has lasted (#1089)

An alert about a problem that goes on is sent again after a while, or when the manager has a new session. The repeat read exactly like the first notice, so nobody could tell a new problem from one that had lasted for hours. From the second notice on, the text now says both:

- In the manager's pane: `… Still true after 6 h 5 min, 2nd notice.`
- In the fleet's alert chat, for each cause: `FLEET ALERT: service_down on 2 bots (a b), still true after 20 min, 3rd notice. Check …`

The time runs from the start of the problem where the check knows it, for example the bot's last tool call, and otherwise from the first check that saw the problem. Only notices that reached somebody are counted. The same words stand in the repeats about a reader that cannot answer, about bots that keepalive no longer watches, about keepalive itself, about a daily job that hangs, about an alert chat whose setting is refused, and about a message that could not be recorded.

When and how often an alert is sent stays the same, and the first notice reads as before. An alert that is open during the update that brings this change keeps its old text until its problem ends.
