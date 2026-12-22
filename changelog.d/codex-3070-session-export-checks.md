### Changed — session export checks (#3070, #2145)

The session export tests now check the fleet opt-out separately from the global Plane switch. They verify the generated settings, replay acknowledgments and recorded summaries in place of ten checks in the bot validation harness.
