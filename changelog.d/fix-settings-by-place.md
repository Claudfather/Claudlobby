### Fixed — a refused setting is named by its place, and `config validate` names what `generate` refuses

`config validate` now names four mistakes in `env` and `secret_files` that only `generate` refused before, or that ended
the command in an internal error: a `..` part in a path of `secret_files`, a path there that begins with `/` and stands
in `external_paths` too, a variable whose name no shell can have, and a number where a text is needed. Each is named by
its bot, its setting and its kind.

A library file whose head has a date that does not exist, such as `2026-13-45`, is now handled like one with any other
mistake in its head: `generate` leaves the head out with a warning, and `config validate` refuses the file by its name
and the place in it. Before, both ended there in Python's words and named no file.

A path in `env` or `secret_files` with a line break at its very end is refused, as one with a line break inside it was.
