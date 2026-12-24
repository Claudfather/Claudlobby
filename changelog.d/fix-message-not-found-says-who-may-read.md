### Fixed — `message show` no longer says "not found" for a message the caller may not read (#3856)

`message show`, `message receipt` and `message wait` answered `message not
found: ID` both for an ID that names no message and for a message between two
others. For both they now say that no message the caller may read has that ID,
with the hint `a bot reads the messages it sent or received, so ask one of the
two; an operator reads those of the fleet selected with --fleet`. The error code
stays `not_found`.
