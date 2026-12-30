### Fixed — `fleet inbox` loads the fleet's tasks once

`fleet inbox` loaded every task of the fleet twice in one call, for the open work and for the questions that wait for a
person, and most of them once more for the blocked workstreams. It now loads them once and uses them for all three. The
answer stays the same.
