### Fixed — only the line that `bot leave-alone` writes is read as a note

A note to leave a bot alone counts until its own end, and never longer than 72 hours from the time of its file. Only the line that `bot leave-alone` writes is read as a note. Anything else in its place counts as a note that can't be read, for 72 hours from the time of its file, and a person can take it away with `--end`. A note whose reason breaks the rules still counts only until its own end; with an empty reason, for the 72 hours. A new session of the bot ends a note, counted in whole seconds.

A note that `bot leave-alone` wrote before this change keeps its end and its words.
