### Added — Check bot effort separately from model choice (#3444)

The private configuration comparison now detects changes to the effort each
bot would start with, including inherited settings. Missing or ambiguous
effort stays unknown. The comparison cannot authorize an update.
