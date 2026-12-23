### Changed — a key can be saved or removed while an update runs (#3401)

An update no longer lists the `.env` files among what it depends on. A key saved, changed or removed at any moment, a new `.env` file, or one that cannot be read after the render, never makes an update refuse, wait or start over. A bot that the update starts reads the newest key.

What the render uses from those files is their on/off switches, such as `SESSION_EXPORT_ENABLED`, and the plan now records those alone: what each resolved to, for the computer and for each team. A switch changed before the update is approved is rendered again by the same run, which says so. One changed after that is left to the next update: the approved contents are published, and `claudlobby host update status` names the switch, its old and new value, and the file that sets it.

An update prepared by the version before this one goes on too: its list of `.env` files is passed over.

First-team setup that stopped at `PLANE_EMIT_ENABLED=0` in a `.env` file goes on once the line is removed, with `claudlobby host update continue`. It used to need a new installation.
