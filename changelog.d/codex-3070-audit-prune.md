### Changed — fleet state audit checks (#3070, #892)

The fleet state tests now run reconciliation with and without enrollment. They verify that an audit reports missing rows and leaves the file untouched, and that enrollment prunes only the fleet’s own departed bot. These tests replace ten checks in the bot validation harness.
