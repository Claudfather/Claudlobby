### Fixed — opening a team's `library` in the Finder no longer makes an update or a new team refuse

The Finder leaves a `.DS_Store` file in a folder that somebody opens. An update counts a team's whole `library` as input, so such a file that appeared, changed or went away between the plan and the first stop read as "configuration input changed", and the update refused. A plain file of exactly that name is passed over now, when an update checks its inputs, and when a new team, a new bot or a team's projects are checked against what was planned. A link or a folder of that name still counts, and so does any other file.

A bot no longer gets that file with its copy of a skill either. Before, opening the folder of a team's own skill made the next `fleet add` or `bot add` say that this computer has changes that aren't live yet, and the next mission or project change was refused. The first update with this version takes the file out of the copies that have it.

### Fixed — a prepared first start whose file changed says which file

When a team's file changed after its first start was prepared, the start refused with "None" as its reason. It names the changed file now.
