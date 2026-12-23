### Fixed — a first goal that was not sent can still be sent after an update

A team's first goal waits when the finish of its start never ran. Any later update, or a mission change, used to make it unsendable for good. The team run with no goal now sends it after an update too, once and only after its card's yes: the message id and the lock come from the start, whatever update it runs under. An update that comes just before the send no longer ends the start with its goal unsent: it answers `goal_unsendable`, the goal keeps waiting, and the next run can send it. The run also refuses `goal_unsendable`, and saves nothing, when the owner or the workspace link changed since the start, or the team moved to another team file; the goal can then be written as a message, and a project change no longer waits for it. A lead changed by an update gets the goal, where the start used to end with it unsent. The computer's own finish, which asks nobody, still runs only under the start's own update.

### Changed — a kept mission that cannot be read says what to do

The refusal names the file and says to move it somewhere else and try again.
