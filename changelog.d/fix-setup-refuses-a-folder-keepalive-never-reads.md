### Fixed — setup refuses the unit folder that keepalive never reads (#2610)

On Linux, `fleet setup` and the guided setup took `~/.config/systemd/user.control`, the first folder in systemd's list.
Bots installed there run, but keepalive never looks for them. Setup now refuses that folder and names the right one,
`~/.config/systemd/user`. The guided setup proposes that one also where `XDG_CONFIG_HOME` points elsewhere, and the
guides name it. An installation that already uses the folder still updates as before.
