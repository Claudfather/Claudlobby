### Changed — Faster local and remote inventory

Common `bot list` and `fleet list` calls load only the command grammar they
need. SSH uses the same operator protocol. Linux also limits the loaded-unit
listing to the selected services during scoped inventory reads.
