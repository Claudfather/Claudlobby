### Fixed — an ordinary update is not held up by the last one's restart notice (#4183, #3447)

If the job `update-restart-notice` could not be put in or taken away at the end of an ordinary update, that update is finished, its record says so, and the next update tries again. An ordinary update also starts when the settings that the last one published can't be verified. A request for the software or the settings alone keeps its stricter rules.
