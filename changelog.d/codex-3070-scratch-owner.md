### Changed — protect rehearsal workspaces during cleanup (#3070)

The A/B evaluation and Plane durability rehearsal share a Python scratch-directory helper. Cleanup now requires the directory and ownership record created for this run. A failed allocation stops the instrument before it installs scratch cleanup (#3070).
