### Changed — `fleet status` says when a bot is restarting for an update, and when its turn needs a look (#2206, #1361)

- **`restarting`:** a bot that an update has taken down read as `down`, which invites a start, though the update brings it back by itself. Its state is now `restarting`, until its session is back or the update is over, and for an hour at most. `bot list` shows the same word under ACTIVITY. `fleet reconcile` had it already.
- **A turn that needs a look:** a bot that hung in the middle of a turn read as `working`, and one whose turn ended on an error as `idle`. The table, `bot status BOT` and `--json` now name three cases:

```text
  ada: in the middle of a turn, with no tool call for 2h10m
  ben: its last turn ended on an error (server_error) 40m ago, and nothing has come after it
  cleo: its session ended in the middle of a turn
```

The last line appears only when tmux answered that the session is gone. When the look itself failed, for example because tmux took too long, nothing is said about the turn.

There is no new limit. Whether a turn has been quiet for too long is still decided by the fleet pulse alone: `fleet status` repeats what the pulse recorded (`activity_stuck`), and drops it as soon as the bot calls a tool, its turn ends, its window shows no turn, or it has a new session. When the pulse takes its verdict back for another reason, for example because the bot's limit was raised, the line stays until one of these things happens, for a day at most. Where the pulse doesn't run, no new line of the first kind appears.

**For a script that reads `--json`:** `state` has the new value `restarting`, where it was `down`, and the new field `restarting_since` says since when. The new field `turn` is null for most bots. Otherwise it has `state` (`quiet`, `failed` or `cut_off`), `since` (null for `cut_off`) and `error` (only for `failed`). `state` itself stays as it was in these three cases. In `bot list --json`, `activity` can be `restarting` too.

**Who reads `state`:** inside Claudlobby only `fleet status` and `bot status` print it, and no script, timer or alert reads it. A manager reads it through the skills `fleet-status`, `checkin`, `selfcheck`, `pi-status`, `delegate`, `bootstrap` and `fleet-ops`, the protocols `fleet-observability` and `fleet-dispatch-capability`, and the `orchestration` expertise. None of them treats `down` as a word to start a bot on, and `fleet-ops` already said that the status reads "restarting for an update". The pulse and the website's `presence` answer from their own reads and stay as they are.
