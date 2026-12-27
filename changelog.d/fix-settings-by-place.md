### Fixed — a refused setting is named by its place, and `config validate` names what `generate` refuses

`config validate` now names four mistakes in `env` and `secret_files` that only `generate` refused before, or that ended
the command in an internal error: a `..` part in a path of `secret_files`, a path there that begins with `/` and stands
in `external_paths` too, a variable whose name no shell can have, and a number where a text is needed. Each is named by
its bot, its setting and its kind. A number there ends the check: the other mistakes are named in the next run, and
`--warn-baseline FILE` leaves the file alone and says so.

A library file whose head has a date that does not exist, such as `2026-13-45`, is now refused like one with any other
mistake in its head: `config validate` names the file and the place in it, and `generate`, which asks the same check
first, refuses with it. Before, both ended there without naming the file.

A path in `env` or `secret_files` with a line break at its very end is refused, as one with a line break inside it was.
