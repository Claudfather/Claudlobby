### Fixed — Host mention guards and provenance follow the staged declarations (#3444)

Managed updates now build both GitHub mention lists from the fleet declarations
used to render the bots, including a reviewed replacement. The composition record
uses the captured fleet and project digests and preserves an absent projects file.
An edit during rendering can no longer change those outputs between checks.
