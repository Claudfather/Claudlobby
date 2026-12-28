### Added — A bot can join a running team from the workspace

A team that was put together in the workspace, with a lead and several jobs, can get one more bot from there. The person chooses it as for a new team: who it is made from, its name, how it talks and thinks, and its job where it has none of its own. One card says what it may do and asks first, that the lead may start, stop and look after it, and which bots restart. After the yes, each bot finishes its step, all of them restart, and the new one starts with its team. `runs/add-bot` in the samples has the card and the endings.

`overview` tells for each team whether it takes a bot (`takes_bot`) and where one that joins stands (`bot_change`).

A team whose file gives its bots a connection, a hook, a plugin or an allow rule of its own takes none this way, because the card couldn't say so. The team's file comes out as with `claudlobby bot add`, which still adds any other bot. The computer doesn't check whether it has the memory for one more.
