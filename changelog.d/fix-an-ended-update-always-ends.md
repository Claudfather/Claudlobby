### Fixed — an update that is told to end no longer misses it

The alert for a held-up update says how to end its run. On Linux the run could miss
that signal now and then: another part of the updater received it, and the part that
waits slept on until the held command ended by itself. It now looks every second.
