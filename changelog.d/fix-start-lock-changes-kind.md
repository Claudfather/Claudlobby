### Fixed — a start that comes second at Claude's lock looks again

At a start, a bot enters its folder as trusted in Claude's `.claude.json`, and its answers in `settings.json`. Before
that it clears away the empty lock file that an earlier version left beside each. When another start was faster, and
was just removing that file or had already made Claude's lock folder in its place, the start gave up with "not entered
in …". It ran its plugin commands without the entry, and only its second look, right before it launches Claude, could
still enter it. Now it looks again at once and waits for its turn, as behind any other lock. The start removes the old
file only while it is still the one it saw, and all this ends with the time limit for the lock.
