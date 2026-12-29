### Fixed — one damaged reason no longer hides what the recorder refused

`/api/trust` lists the newest events that the recorder refused, each with its reason from a small file beside it. When one of those files held bytes that are no readable text, the whole answer failed. The unreadable part of that reason now shows as a replacement character, as `claudlobby plane spool list --quarantined` already does, and everything else is shown as before.
