### Fixed — a bot stopped while an update prepares no longer stops the update

An update notes which bots run, prepares, and then stops them. A bot that `bot stop` or `fleet stop` took down in between
made the update stop half-way, with the schedules already paused, and `host update continue` stopped at the same place.
Now the update goes on and leaves that bot down. The same holds for a stop with `--now`, and an update that such a stop
has already halted goes on with `host update continue`.
