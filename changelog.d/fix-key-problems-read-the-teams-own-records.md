### Fixed — the key check and the brief read a fleet's key problems without reading its whole history

The hourly key check and every brief look up the problems that a fleet has with its keys. For a handful of records they
read every event that the fleet ever recorded, so they cost more with each day. They now start at the events about the
fleet itself, where these records stand. When a key gave no answer, the check also read every measurement on record; it
now starts at the fleet's own bots. The answers stay the same.
