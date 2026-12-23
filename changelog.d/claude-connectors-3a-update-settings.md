### Changed — a key can be saved or removed while an update runs (#3401)

An update no longer lists the `.env` files among what it depends on. A key saved, changed or removed at any moment never makes an update refuse, wait or start over, and neither does a new `.env` file in a folder that is already there. So `host update apply` closes an update and starts a new one only when another file changed, such as a team's, and never for a saved key. A bot that the update starts reads the newest key.

Before the approval, an update stops while every bot runs when a `.env` file can't be opened, because no bot could start with it. It names the file, and `claudlobby host update continue` goes on once the file is readable again. After the approval it goes on, and a bot can't start while its file can't be opened: `claudlobby host update status` names the file and the command that brings the bot back.

What the render uses from those files is their on/off switches, such as `SESSION_EXPORT_ENABLED`, and the plan now records those alone: what each resolved to, for the computer and for each team. A switch changed before the `prepare` stage is rendered again by the same run, which says so. One changed after that is left to the next update: the approved contents are published, and `claudlobby host update status` names the switch, its old and new value, and the file that sets it.

An update prepared by the version before this one goes on too: its list of `.env` files is passed over.

First-team setup that stopped at `PLANE_EMIT_ENABLED=0` in a `.env` file goes on once the line is removed, with `claudlobby host update continue`. It used to need a new installation. `bot add` now refuses for that line at its plan, as `fleet add` does, and both name the file and say to add the team or bot again.

A team's or a bot's own `.env` that is not text no longer stops an update, as one of the computer's never did, because a bot can start with it. `config validate` warns (`env-not-text`), with the file and the line. That command, `host doctor` and the connector copies go on without such a file's settings.
