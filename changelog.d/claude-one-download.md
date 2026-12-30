### Changed — Setting up a computer downloads the history once

Preparing a computer for the workspace fetches Claudlobby twice: a trial copy that is checked and removed, and the
copy that stays. The trial copy now comes without its history, and the trial Python environment without pip. The pinned
commit is compared in both copies and the packages are checked by their hashes, as before. A download of the history
that breaks off, or a pip that can't be unpacked, is now found in the copy that stays: the preparation says so, and the
next one finishes it. It also no longer waits a moment for a step whose output is already over.
