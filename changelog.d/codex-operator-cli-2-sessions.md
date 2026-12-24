### Added — Bounded session observations for the bot directory

The directory reader now checks each published bot's private session and
reports recent activity separately. Unavailable probes leave the affected
sessions unknown. This prepares the live directory without changing the
existing commands.
