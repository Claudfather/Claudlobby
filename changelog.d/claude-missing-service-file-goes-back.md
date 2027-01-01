### Added — `config apply` puts a missing service file back, and names what a yes replaces

When the published service file of a bot or a job was missing from its generated folder, every update refused, `claudlobby config apply` too, and nothing said how to go on. `config apply` now puts the file back with its published content and mode. The service manager's own copy has to be the published one; for a stopped bot without a copy there, the file comes from the same settings that made it. A service file that was changed by hand still refuses. `claudlobby update` and `host update apply` stay as strict as before.

The review of `config apply` now names each generated file that is not as it was published, before it asks: a missing one goes back, and one that was changed by hand is replaced or removed by the yes. Before, such a file was replaced without its name, or, beside an edit that changed it too, the review could not be approved (`output_review_required`, which is gone). With `--json` the files are in `outputs`. The review also says plainly that a yes stops what runs on the computer and starts it again.

A refusal because of such a file now says what helps, in `bot start`, `fleet start` and the other commands that name it.
