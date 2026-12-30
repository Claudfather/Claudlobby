### Changed — Setting up a computer downloads the history once

Preparing a computer for the workspace fetches Claudlobby twice: a trial copy that is checked and removed, and the
copy that stays. The trial copy now comes without its history, and the trial Python environment without pip, which the
environment that stays unpacks anyway. The pinned commit, the package hashes and the checks before anything is
installed are the same. The preparation also no longer waits a moment for a step whose output is already over.
