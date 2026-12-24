### Fixed — Open assignment help without an approval prompt

Fleet roles can run `claudlobby assignment --help` with the shared fleet operations skill.

### Fixed — first-team engineers can edit the approved project by its real path

New local-project teams can read the selected folder using its real path. Only the engineer gets a real-path edit rule for that folder, and the reviewer remains read-only.

### Changed — Guide the local-project team through its first reviewed task

The lead admits work against the approved folder and includes usable reviewed content and the artifact's project-relative path on the task and in the original conversation. The engineer hands the exact artifact path to an independent reviewer. Workers can correct a native tool's path format on the same authorized file and record genuine blockers on their assignment.

### Fixed — Return a complete reviewed file in the original conversation

Local-project leads can return a complete shareable reviewed text artifact as one reply while retaining its relative path in the task summary.

### Changed — Rooms reads in chronological order with a compact message editor

Rooms combines recorded messages into one stream, names each sender and recipient, and keeps the message editor below the history on desktop and phones. A reader can narrow the recent stream or jump back to the latest activity. Open a message to inspect its recorded delivery and related task without leaving the conversation.

### Added — Open your direct conversation from a bot name or recipient

On computers that verify the signed-in actor, select a recipient or a bot name to read exact messages between you and that bot. My messages gathers your conversations for the selected team. Escape and Team chat return to the team's stream.

### Added — verified viewer identity for room filters

- Authorized message contexts can identify their local human actor so Rooms can filter messages for the signed-in viewer while keeping existing sending and receipt checks.

### Changed — after a marked Launch on Linux, the computer starts the setup finish itself

After a Launch whose team card carried the messages mark, the setup guide starts the terminal's existing setup waiter once, detached, where one shared check holds (a Linux service manager, not the managed Mac runtime, a launcher the waiter accepts). When the Launch is healthy and done, the waiter runs the same finish with no terminal: messages on for that team under the card's name and the card's goal sent to the lead once, and nothing else. This is the one exception to "owner changes require an interactive operator terminal"; an approval without the mark is still refused, and every other owner command still needs a terminal. The Launch result keeps exactly its five keys. Who will finish is recorded and reported by the status run as `setup.finish` (`starter` `computer`, or `page` with `not_supported` or `waiter_unavailable`), with `running` from a lock probe while the record says in progress, so a finish that died is read as stale. A waiter that cannot start never turns the Launch into an error; the page finishes. The waiter's output goes to `state/setup-finish-<id>.log` (created once, mode 0600) and carries neither the name nor the goal. One attempt, no retry. On a Mac nothing is started and the page finishes, as before. Not reachable from the website until its core pin moves. (#3117)

A browser disconnect after Launch is recorded still lets the guide start Finish after the listener drains. If an interrupted Finish left a pending goal, a status check reads the original request before offering to send.
