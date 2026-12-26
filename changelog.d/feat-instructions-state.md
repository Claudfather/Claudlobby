### Added — open work says how far its instructions got (#3578)

An assignment whose instructions were never sent and one that its bot had not accepted yet both read `assigned` in every list.
The new field `instructions_state` tells them apart in `assignment show`, `brief`, `fleet inbox`, `fleet status` and the task
answers of the owner's page: `none` (no delivery is on record), `typed` (they were typed, or may have been, and nothing shows
yet that they arrived), `received`, and `not_in` (every attempt failed, or they arrived cut or altered). It is null when the
record can't tell, as for an older assignment that names no message, or when a person holds the assignment. The texts show it
until the bot accepts. The statuses of the deadline watch stay as they are.
