### Fixed — Keep pending settings out of software updates (#3448)

Software updates can retain inherited job times and recover verified local resource text after a one-time upgrade. An official installation that already advanced past its original fixed commit can follow tested releases without replacing its preparation record. Updates stop when they cannot verify local files or connector selection.

The first upgrade from `5da37808` requires explicit consent to the new `plane prune` retention policy for old tool-call and uncommitted-work events.
