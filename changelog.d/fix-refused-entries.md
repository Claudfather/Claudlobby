### Fixed — a refused entry of `fleet.yaml` is named by its place and its keys

When a team's file holds an entry that can't be used, the message now says where it stands and what it is: the bot or
`defaults`, the setting, the entry's number, and its keys or its kind, such as "tools entry 2 has no usable form, got a
mapping with the keys notes, other". Before, the message printed the entry as Python writes it, and the reader had to
search for it. A mistake in the YAML itself is named by its file, `fleet.yaml` or the `projects.yaml` beside it, by the
place in that file and by what is wrong there.
