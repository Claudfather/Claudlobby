### Added — `bot stop --now` and `fleet stop --now` say that a step in progress may be cut off

`--now` does what a stop already does: it stops the bot at once, even in the middle of a step. A plain stop is
unchanged. The flag comes first, so that scripts and guides that need the bot down when the command returns can
say so before a plain stop learns to let a step finish. The canary's teardown and the memory planning guide now
use it.
