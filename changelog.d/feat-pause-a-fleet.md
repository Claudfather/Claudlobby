### Added — `fleet pause` and `fleet resume` hold a fleet's check-in beat (#2065)

`claudlobby fleet pause --reason "…"` keeps the check-in beat from starting new work in a fleet, at no model cost, until `fleet resume`; a person or the fleet's own manager may say it. No bot is stopped: running work goes on, and alerts, the overdue digest and messages still come. `fleet status` and `brief` say that the fleet is paused, since when, by whom and why.
