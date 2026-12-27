### Added — one message when the computer restarts in the middle of a host update (#4006)

When the computer restarted during `claudlobby host update`, the update stayed stopped, no bot could start, and nobody was told. The alert chat now gets one message for each such restart:

```text
FLEET ALERT: The computer restarted in the middle of a host update (root /srv/claudlobby, phase quiesce). No bot can start until the update ends. To go on with it and bring the bots back, run `claudlobby host update continue --expected-request UUID` from a shell outside any bot session.
```

- **It only tells.** A person still goes on with the update.
- **Only of a run that the restart cut,** once that run had begun to hold the bots back. An update that was still in its preparation, that waits for a person's approval, or whose run had ended before the restart, is not told of.
- **One message at most.** The job waits up to an hour for the network and then tries once. It does not try again when that fails, because a message that the chat did not confirm can have arrived all the same.
- **It is a job of the computer, `update-restart-notice`, and on by default.** To switch it off, set `host.jobs.update-restart-notice.enroll: false` in this computer's own settings and run `claudlobby host update apply`. The end of that update removes the job, and no later update brings it back. `host update apply` no longer says "Nothing to do" when only this setting changed, or when the last update could not put the job in or take it away.
- **`claudlobby host update status`** says that the computer has restarted since the last run ended, and that no bot can start until the update ends, also when the update had not stopped one yet. After a finished update it also says when the job could not be put in or taken away; that never makes the update fail.
- **The update that brings this job is not covered yet,** because the end of an update puts the job in, once everything is back. After an update that left something down, the job stays as it was until `claudlobby host update continue` or the next update has brought everything back.
