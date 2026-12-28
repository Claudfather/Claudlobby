### Fixed — a refused `env` or `secret_files` entry is named by its place

When `generate` refuses a path of `secret_files`, such as one with a ".." part, the message now names the variable and the
kind of mistake. Before, it printed the path and left the reader to find the mistake in it. A variable of `env` or
`secret_files` that is not a valid shell identifier is shown by its start, as far as that is a plain name. What is refused
stays the same.
