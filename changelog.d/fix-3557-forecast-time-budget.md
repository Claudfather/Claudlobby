### Fixed — `host update plan` reports a forecast that runs out of time as a time-out, not as a fleet change (#3557)

When a read in the forecast ran out of time, the forecast reported `observation_changed`, telling the operator that the fleet had changed while it was read. It now reports `inspection_unavailable`, as for any forecast that cannot finish. The forecast's time bound rises from 5 s to 8 s, so the operator gate's reads on a slow host fit inside it; a forecast that is going to fail takes up to 3 s longer to say so.
