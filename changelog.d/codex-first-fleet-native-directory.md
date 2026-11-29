### Fixed — Prepare the first fleet’s persistent Linux user-unit directory

First-fleet preparation can create the selected persistent systemd user-unit directory when the running manager lists it under the operator’s home. The default location remains eligible when the shell uses a different XDG configuration directory. Creation requires an owned path without group or world write access. Plan-only preparation still starts no native services.
