### Fixed — Preserve team settings on the first Linux upgrade from 2502c6a6 (#3448)

The one-time installer can now verify an official installation prepared at 2502c6a6 and keep its published settings and inherited job times. Pending edits stay unpublished. A linked team file must still match the published copy and stay outside managed files.

On `2502c6a6` and `5da37808`, use only the reviewed first-upgrade installer. The old `host update apply` cannot ask for confirmation when a mount was left out. If the installer cannot verify the mount, keep the original installation and pending edits intact.
