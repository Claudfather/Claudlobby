### Added — `bot stop --now` and `fleet stop --now` say that a step in progress may be cut off

`--now` stops the bot at once, even in the middle of a step. It is for scripts and guides that need the bot down
when the command returns. The canary's teardown and the memory planning guide now
use it.
