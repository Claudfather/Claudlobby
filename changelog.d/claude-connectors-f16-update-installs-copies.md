### Changed — a managed update installs its connector copies before it stops any bot (#3399)

`host update apply` now installs the pinned connector copies its new version needs while every bot still runs, in a new `connectors` stage between `render` and `prepare`. It uses the installer of `host cache warm`, with the new version's own code. A copy that fails, or whose installer runs into the 1,200 s stage limit, never stops the update: it is recorded, the others install, and its servers start through npx or uvx until it is there. While copies install, `apply` says how many are left and that every bot keeps running. `host update status`, what `apply` prints and `host doctor` name each missing copy and why; a copy's reason goes through the updater's redaction before it is kept or printed. The stage finds npm and uv on the `PATH` the daily job has, and everything it started is stopped when it ends, or when `apply` itself does. `host update continue` skips the copies that are already there.

The daily download is now a fleet job of its own, `connector-copies` (03:45, one minute later for each fleet before it), and `reload-fleet.sh` only refreshes plugins. The new job holds neither the reload's lock nor the installation's, so a download that never ends delays no reload and no update. A copy that fails makes the job fail, which the failed-unit alerts report. `fleet-pulse` reports a download that has been at one package for over a day as `connector_copies_stuck`, and still reports a reload that has been at one step for over a day. When another warm is already filling npx's or uvx's shared cache, the daily job leaves those packages for its next run without failing.

An `.npmrc` is found through a variable only when that variable is npm's own `NPM_CONFIG_USERCONFIG`, in any letter case.

The updater, and the check the installed `claudlobby` command makes before it runs, read the update record, `state/update.json`, as a plain file.

An install that was killed leaves a temporary folder beside its copy; the next install in that folder's parent removes it. Installer output that is not UTF-8 is quoted as far as it can be read, and the other packages still install. `host doctor` looks for npm and uv where the jobs do.

**What to do:** the update that brings this change installs no copies by itself, because the version already on the computer runs it and does not know the new stage. After it, run `claudlobby --fleet <fleet> host cache warm` for each fleet, or wait for the job at 03:45; a bot uses a new copy from its next start. Every later update does this itself. Going back to a version from before this change isn't supported yet: an update refuses a target that removes a job it has installed.

An installation of the older, sealed kind that has not been converted yet can't be converted straight to this version, because the conversion refuses a version that adds a job. Convert it to a version from before this change first, then update as usual.
