### Changed — on Linux, the bots that an update stopped come up together

After an update, the bots of a computer started one after the other: each one's unit waited its few seconds, then the
bot came up, and only then the next one's turn came. With eight bots that added up to minutes. The update now asks
systemd for the start of every bot and then watches one after the other until each has reported ready, so the few
seconds of each no longer add up. The bots still begin their sessions about 8 seconds apart, as after a restart of the
computer. The same holds for the first start of a team and for a team or bot that is added.

A bot that doesn't come up holds up no other. An update that is cut off in between goes on with `claudlobby host update
continue`, which watches the bots that were asked for, and asks for the rest and for one whose start was lost with the
computer. A stop that somebody asks for once the bots were asked for is carried out when the update has ended. The alert
and `host update status` say of how many bots nobody has looked yet whether they run, and don't call them stopped. A Mac
starts them one after the other as before.
