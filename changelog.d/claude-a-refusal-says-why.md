### Changed — The website can say which file kept an update from starting

An update doesn't take in a local file that changed since the bots' settings were published: it stops before it starts,
and nothing is stopped for it. The website's own read of that ending only said that it was refused. It now tells apart
the settings of the bots' Claude account and any other local file, such as `~/.gitconfig` or a team's own library.
