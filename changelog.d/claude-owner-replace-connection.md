### Fixed — a computer that loses power while it stores an owner approval can be reached again

A kill or a power loss in the middle of a write to the owner database left a half-written change that
only a later write could undo. Every read refused until then, so the owner service answered nobody and
could not start. A read now undoes it first, and finds what was stored before that write. Writes also sync
the folder, so a restart right after a change was reported as done doesn't undo it.

### Added — one owner connection can replace another in a single write

A computer connected before can be handed to another person, account or workspace: the old pairing, link,
sessions, waiting requests and action grants end together with the start of the new ones, after a yes at
the computer. Until then the old connection works. This is the stored half; no command uses it yet.
