### Fixed — an update replaces a service of the computer that keeps stopping

On Linux, one of the computer's own services, such as the recorder, can be between two restarts when an update begins. The update now treats it as a service that is meant to run: it stops it, clears the failure that is left, and starts it from the new version.

- **An update that can't pause something does not begin.** A bot that keeps failing to start, a unit that was given up or one that is just stopping ends the update before anything is stopped. The message names the unit and what to do.
- **On a Mac** the update ends in the same way, before anything is stopped, when a job keeps stopping and being started again. It looks twice, so a job that is only being started again after a normal end doesn't end it.
- **Nothing changes** for a service that runs, that was stopped or that is switched off.
