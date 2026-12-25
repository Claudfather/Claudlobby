### Fixed — a required plugin counts as installed only at the user scope (#3303)

A bot's start took a required plugin for installed when its name stood anywhere in Claude Code's registry, also when the
entry was for a single directory. With the user-scope entry gone, no start installed the plugin again. A start now asks
for the user-scope entry and installs the plugin when there is none. `claudlobby config validate` asks the same. When
the registry cannot be read, a start neither installs nor updates plugins, and its alert says so.
