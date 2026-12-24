### Fixed — a bot's busy age no longer reaches back over time in which nobody saw it (#2496)

`fleet status` shows how long a bot has been busy without a pause, and marks it when that is over two hours. It joined two
busy stretches even when no sample lay between them, for example while the computer was off, so the age could be hours too
long. A gap of more than ten minutes now ends the stretch. The same goes for how long a bot has been idle.
