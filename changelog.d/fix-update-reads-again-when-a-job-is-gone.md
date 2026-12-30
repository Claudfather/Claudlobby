### Fixed — An update on a Mac no longer stops because another program's job came and went

- `claudlobby host update apply` looks at every job on the computer before it stops anything. A Mac's own short-lived
  jobs, which Spotlight starts while it indexes, can be listed and gone a moment later, and the update was then
  refused. It now looks again, up to three more times within about five seconds, as the check before other host commands
  already did. If it still can't tell whose job it is, it refuses as before, and says to try again.
- That look is also quicker: about a second on a Mac with hundreds of jobs, where it took ten.
