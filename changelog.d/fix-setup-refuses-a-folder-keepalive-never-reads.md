### Fixed — setup refuses the unit folder that keepalive never reads (#2610)

On Linux, `fleet setup` and the guided setup took `~/.config/systemd/user.control`, the first folder in systemd's list.
Bots installed there run, but keepalive never looks for them. Setup now refuses that folder and names the right one,
and the getting-started guide names it too. An installation that already uses the folder still updates as before.
