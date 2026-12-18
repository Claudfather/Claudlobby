### Added — Preview a managed update locally

`host update plan FULL_COMMIT` compares pending declarations with the published
ones and estimates current service effects without fetching or preparing an update.
The forecast reports what remains unverified and exits 6. It grants no consent.
