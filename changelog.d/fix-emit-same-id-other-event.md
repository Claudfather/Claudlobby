### Fixed — A second event under a stored ID is no longer called a duplicate when it says something else

`claudlobby plane emit` compared only the event ID and the kind of event. Another
action, task or sender under the same ID was answered with "duplicate", a
success, and was lost. Now the event is compared with the stored one. The same
event again is still a duplicate. Another one is refused with exit 2, and the
answer names the fields that differ, never what they hold. One that waited in
the spool or among the staged batches goes into quarantine
(`claudlobby plane spool list --quarantined`). (#4154)
