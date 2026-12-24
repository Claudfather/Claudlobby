### Fixed — `message show` no longer says "not found" for a message the caller may not read (#3856)

`message show`, `message receipt` and `message wait` answered `message not
found: ID` both for an ID that names no message and for a message between two
others. For both they now say that no message the caller may read has that ID,
with the hint that a message can be read by its sender and its recipient only.
The error code stays `not_found`.
