### Changed — an update that is refused while it is being prepared closes itself

An update that its own preparation refused stayed on record, though nothing had been stopped for it. `host update continue` gave the same refusal again, and every other update waited behind it, the one with the repair included (#2733). Now it closes itself. `host update apply` says why it was refused, that nothing was stopped, and that the update was closed. Fix the cause, then run `claudlobby host update apply` again, for the same version or a later one.

- Until the next update, `claudlobby host update status` says the same under `closed`.
- An update that was only cut off, by the updater's own time limit on a step, a signal or a computer that went down, stays on record for `claudlobby host update continue`. `host update apply` with another commit now closes it and starts that one.
- A first installation, a sealed conversion and a reviewed mission or project edit stay on record after a refusal, as before.

A refusal is handled by the version that is installed at that moment, so this counts from the update after the one that brings it.
