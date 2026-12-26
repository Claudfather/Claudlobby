### Changed — A project's card names the bots that restart, each with the step it is in

One that somebody stopped isn't among them and stays stopped. The card stays open for its 10 minutes.

### Added — The overview tells how the last change of a team's projects stands

`projects_change` has the project's name, whether it was added or taken off, and `changing`, `done`, `refused` or `failed`.
After a change that was refused because bots were at work, it names them, and so does `setup/projects`. A change whose run
was cut off, as by a power cut, reads as `failed`, and so does a mission's.
