### Fixed — a malformed staged event no longer blocks later batches (#1657)

When a staged batch contains an event that is not a JSON object, the Plane
daemon now quarantines the whole batch with a reason and continues replaying
the queue.
