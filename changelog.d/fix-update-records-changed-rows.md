### Fixed — the plane registry shows a changed bot as it is after an ordinary update (#3768)

When an ordinary `host update apply` changed what a bot is made of, the plane registry kept the bot's old row. `plane registry --show` and the equipment and inventory views showed the bot as it was, and `plane registry --verify` reported a difference from then on. An update now ends by recording what it changed, with one registry scan for each team that has a row no other team's scan brings in. A team that did not change gets none, and an update that was cut off and continued records once.

The bots are started before the scan, and a scan that fails stops nothing: `host update status` names the team that the registry still shows as it was, and why, and the next update tries again. A new team or a new bot still needs its scan before it starts.
